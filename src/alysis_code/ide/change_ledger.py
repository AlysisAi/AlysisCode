from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, suppress
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, NamedTuple

from ..branding import canonical_user_data_dir, env_get
from ..file_lock import acquire_file_lock, release_file_lock
from ..git_safe import (
    build_git_cmd,
    build_git_process_env,
    check_ignore_input,
    check_ignore_output,
)
from ..patient_wait import PatientLimit, report_progress
from ..process_reaping import CommandCancelledError, run_patiently
from ..tools.fs import _private_name, classify_sensitive_path
from .known_files import (
    KnownFile,
    ProjectRepository,
    as_known_file,
    in_batches,
    read_index,
    write_index,
)

_logger = logging.getLogger(__name__)
_SESSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_KINDS = frozenset({"baseline", "turn", "step", "revert", "redo"})
# What changed between two turns: the person's own edits, another chat's, a command's. It is
# recorded only underneath the turn that follows it, so it is never a session's newest checkpoint,
# never listed, and never offered to undo.
_TURN_START_KIND = "turn_start"
_RECORDED_KINDS = _KINDS | {_TURN_START_KIND}
_MAX_DIFF_BYTES = 2 * 1024 * 1024
_DEFAULT_MAX_FILE_BYTES = 25 * 1024 * 1024
_DEFAULT_MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024
_READ_BYTES = 1024 * 1024
# One Git process. Reading a batch of large files takes minutes when other programs use the
# whole processor, and starting Git alone can take one.
_GIT_WORK = PatientLimit(quiet_s=120, longest_s=1800)
# File times count as older than a look at the project only when they are older by this much:
# some disks keep them in steps of two seconds.
_FILE_TIME_SLACK_NS = 5_000_000_000
# How long looks at the whole project may hold up one step, and one message in total.
_LOOK_SECONDS = 1.0
_LOOK_SECONDS_IN_TOTAL = 5.0
# Hardly anyone saves a file just while a command runs that is over sooner than this.
_BRIEF_COMMAND_NS = 5_000_000_000
# What a chat's steps wrote is of use to other chats only while their commands run.
_STEP_NOTES_KEPT_NS = 24 * 60 * 60 * 1_000_000_000
_ABANDONED_SCRATCH_SECONDS = 24 * 60 * 60
_ZERO_OID = "0" * 40
_SESSION_REF_PREFIX = "refs/heads/sessions/"
_METADATA_PREFIX = "Alysis Code-Checkpoint-Metadata: "
_PENDING_OPERATION_VERSION = 1
_CHECKPOINT_METADATA_VERSION = 2
_MAX_OMITTED_PATHS = 10_000
_ALL_PATHS_NON_REVERTIBLE = "*"
# Checkpoints hold a file's exact bytes. A project's own rules (line endings, keyword expansion,
# large-file pointers, encodings) would store something else, and a restore could not give the
# person's file back. This file outranks every .gitattributes of the project and the user.
_ATTRIBUTES = "* -text -ident -filter -working-tree-encoding\n"
_EXACT_BYTES_VERSION = "1"
# Every Git process writes the whole index again, so a project of 20,000 files saved in small groups
# spends most of its first restore point on that.
_BULK_FILES = 2000
_BATCH_FILES = 128
# Below this, reading the files is quicker than starting Git to ask about them.
_WORTH_ASKING_ABOUT = 100
# A virus scanner looks at each file before it opens. Several can wait for theirs at once.
_READERS = 8
_READ_AT_ONCE = 64
# Larger files, mostly pictures, are opened a second time by Git instead of being held here. Handing
# their contents over would take longer than that, and memory for all of them at once.
_HELD_FILE_BYTES = 128 * 1024
_HELD_BYTES = 32 * 1024 * 1024
# So many groups of contents are saved at once.
_STORING = 3
# A file changed this recently could change again without its time showing it: disks keep times in
# steps of up to two seconds.
_SETTLED_NS = _FILE_TIME_SLACK_NS
# Other chats of the project hold the database while they save what changed, and the system frees
# it when their engine ends, so whoever holds it for long is still working.
_BUSY_TIMEOUT_SECONDS = 300.0
_BUSY_MESSAGE = "Checkpoint storage is busy. Try again in a moment."
_EXCLUDES = """\
/.git/
/.alysis/
**/.env
**/.env.*
!**/.env.example
!**/.env.sample
!**/.env.template
**/*.pem
**/*.key
**/*.p12
**/*.pfx
**/id_rsa
**/id_ed25519
**/credentials.json
**/service-account*.json
"""


class ChangeLedgerError(RuntimeError):
    """A safe, user-displayable checkpoint failure."""


class ChangeLedgerBusyError(ChangeLedgerError):
    """The computer was too slow for a checkpoint step; the same step can work later."""


class StaleWorkspaceError(ChangeLedgerError):
    """The workspace no longer matches the state being reversed."""


class _TooMuchLeftOut(ChangeLedgerError):
    """More files would be left out of a restore point than its record can name."""


def _checkpoint_storage_directory(workspace_root: Path, storage_root: Path | None = None) -> Path:
    workspace = workspace_root.expanduser().resolve(strict=True)
    workspace_key = hashlib.sha256(
        os.path.normcase(os.fspath(workspace)).encode("utf-8")
    ).hexdigest()[:24]
    override = str(env_get("ALYSIS_DATA_DIR") or "").strip()
    default_data_dir = Path(override).expanduser() if override else canonical_user_data_dir()
    base = (storage_root or default_data_dir / "checkpoints").expanduser().resolve()
    try:
        base.relative_to(workspace)
    except ValueError:
        return base / workspace_key
    raise ChangeLedgerError("Checkpoint storage must be outside the workspace.")


def checkpoint_storage_exists(workspace_root: Path) -> bool:
    """Check for durable checkpoint state without initializing storage or launching Git."""
    storage = _checkpoint_storage_directory(workspace_root)
    return (storage / "ledger.sqlite3").exists() or (storage / "objects.git").exists()


@dataclass(frozen=True)
class ChangeRecord:
    status: str
    path: str
    previous_path: str | None = None


@dataclass(frozen=True)
class Checkpoint:
    checkpoint_id: str
    session_id: str
    turn_id: str | None
    step_id: str | None
    parent_id: str | None
    commit_oid: str
    kind: str
    created_at: str
    message: str
    changes: tuple[ChangeRecord, ...]
    omitted_paths: tuple[str, ...]
    non_revertible_paths: tuple[str, ...]
    reverts_id: str | None = None
    redoes_id: str | None = None


# How a folder is told apart from a file where a file's mode and object are compared.
_FOLDER = ("040000", "directory")


@dataclass(frozen=True)
class _StageResult:
    omitted_paths: tuple[str, ...]
    non_revertible_paths: tuple[str, ...]


@dataclass(frozen=True)
class _TurnStart:
    """The workspace as it was just before a turn's first change."""

    tree_oid: str
    staged: _StageResult


@dataclass(frozen=True)
class _OpenTurn:
    """What a turn that is not saved yet leaves for the next engine, should this one be ended."""

    owner: str
    head_id: str
    # The turn's start, or None where that is the head itself.
    tree_oid: str | None
    non_revertible_paths: tuple[str, ...]
    # The files it changed so far, each with its size and time right after (None: it is gone).
    touched: dict[str, list[int] | None] = field(default_factory=dict)


@dataclass(frozen=True)
class _RestoreMutation:
    rel_path: str
    before_identity: tuple[str, str] | None
    after_identity: tuple[str, str] | None
    displaced_path: Path | None


class LeftOut(NamedTuple):
    """Files Alysis changed that an undo leaves as they are."""

    # Others changed them too, or may have.
    shared: list[str] = []
    # Too large for a checkpoint.
    too_large: list[str] = []
    # Repositories inside the project. No checkpoint holds their files.
    repositories: list[str] = []


@dataclass
class TurnFiles:
    """The files Alysis changed for one message, told apart from what anyone else changes.

    The person, or another chat, may edit the project between two messages and while Alysis
    works. An undo must leave that alone.
    """

    # The project without Alysis's changes, which is what an undo goes back to, and its files:
    # mode, object and size of each.
    before: _TurnStart | None = None
    saved: dict[str, tuple[str, str, int]] = field(default_factory=dict)
    # The saved files by the spelling that this disk takes for the same file.
    names: dict[str, str] = field(default_factory=dict)
    # Whether a file is still as a reply left it that was cut off before this message.
    left_before: Callable[[str], bool] | None = None
    # Files no checkpoint holds, such as ignored ones.
    never_saved: set[str] = field(default_factory=set)
    # Each file as Alysis's last step left it. None: the file is gone.
    left: dict[str, tuple[str, str] | None] = field(default_factory=dict)
    # Files looked at right before a step that names them, and when.
    named: dict[str, int] = field(default_factory=dict)
    # Files where changes of others are on top of Alysis's, or may be. An undo leaves them alone.
    shared: set[str] = field(default_factory=set)
    # Files that only commands changed. Whether the person saved one meanwhile can't be seen.
    # True: the command ran so long that this is likely enough to ask.
    during_commands: dict[str, bool] = field(default_factory=dict)
    # Files that others changed since the message began.
    others_worked_on: set[str] = field(default_factory=set)
    command_runs: bool = False
    # When the whole project was last looked at, and how long looks held up the message.
    looked_at: int = 0
    look_seconds: float = 0.0
    # Looking at the whole project takes too long on this computer. Then only the files a step
    # names can be told apart.
    too_large: bool = False
    # Alysis's steps left every file as it was, so there is nothing to save.
    nothing_changed: bool = False


class ChangeLedger:
    """Durable, external Git-backed checkpoints for one workspace.

    The object database, index, refs, and metadata live below the Alysis Code user
    data directory (or an injected test directory). The developer's repository,
    index, branches, configuration, and hooks are never used or changed.
    """

    def __init__(
        self,
        workspace_root: Path,
        *,
        storage_root: Path | None = None,
        max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
        max_snapshot_bytes: int = _DEFAULT_MAX_SNAPSHOT_BYTES,
        git_limit: PatientLimit = _GIT_WORK,
    ) -> None:
        self.workspace_root = workspace_root.expanduser().resolve(strict=True)
        if not self.workspace_root.is_dir():
            raise ChangeLedgerError("Checkpoint workspace must be a directory.")
        self.storage_dir = _checkpoint_storage_directory(self.workspace_root, storage_root)
        self.git_dir = self.storage_dir / "objects.git"
        self.index_dir = self.storage_dir / "indexes"
        self.database_path = self.storage_dir / "ledger.sqlite3"
        self.pending_operation_path = self.storage_dir / "pending-operation.json"
        self.max_file_bytes = max(1, int(max_file_bytes))
        self.max_snapshot_bytes = max(self.max_file_bytes, int(max_snapshot_bytes))
        self.git_limit = git_limit
        self._lock = threading.RLock()
        self._turn_starts: dict[str, _TurnStart] = {}
        self._open_turns: dict[str, _OpenTurn] = {}
        self._initialize()

    def ensure_baseline(self, session_id: str) -> Checkpoint:
        return self._first_checkpoint(_validate_session_id(session_id))[0]

    def _first_checkpoint(self, session: str) -> tuple[Checkpoint, bool]:
        """The chat's newest checkpoint, and whether it was made here because it had none.

        Reading a large project takes minutes on a slow computer. The database is not held
        meanwhile, or every other chat of the project would wait for it. What was read is
        saved only if the chat is as it was and no undo changed the files in between.
        """
        while True:
            with self._lock:
                self._reconcile_storage(session_id=session)
            with self._connect() as db:
                db.execute("BEGIN")
                base = self._capture_base(db, session)
            owner, head, _restores = base
            if head is not None:
                return head, False
            with self._private_index() as env:
                tree_oid, staged, failure = "", _StageResult((), ()), None
                try:
                    self._read_tree(None, env=env)
                    staged = self._stage_workspace(
                        env=env,
                        paths=None,
                        inherited_non_revertible=(),
                        require_every_path=False,
                    )
                    tree_oid = self._write_tree(env=env)
                except ChangeLedgerError as exc:
                    failure = exc
                with self._lock, self._connect() as db:
                    db.execute("BEGIN IMMEDIATE")
                    if (
                        self.pending_operation_path.exists()
                        or self._capture_base(db, session) != base
                    ):
                        continue
                    if failure is not None:
                        raise failure
                    # It knows each file it read, so the next look need not read them again.
                    with suppress(OSError):
                        os.replace(
                            env["GIT_INDEX_FILE"], self._session_git_env(owner)["GIT_INDEX_FILE"]
                        )
                    result = self._save_staged_locked(
                        db,
                        session_id=owner,
                        head=None,
                        turn_start=None,
                        tree_oid=tree_oid,
                        staged=staged,
                        turn_id=None,
                        step_id=None,
                        kind="baseline",
                        message="Initial workspace baseline",
                    )
                    db.commit()
                    return result, True

    def _capture_base(
        self, db: sqlite3.Connection, session: str
    ) -> tuple[str, Checkpoint | None, str]:
        """What a checkpoint builds on: its lineage, that lineage's head, and the undos so far."""
        owner = self._lineage_owner_locked(db, session)
        restores = db.execute(
            "SELECT value FROM ledger_schema WHERE key = 'workspace_restores'"
        ).fetchone()
        return owner, self._head_locked(db, owner), str(restores["value"]) if restores else ""

    def begin_turn(self, session_id: str) -> None:
        """Remember the workspace as it is now, before the turn that starts changes it.

        A turn's checkpoint is the difference to its parent. The parent was saved when the
        previous turn ended, so without this everything edited in between, by the person, by
        another chat or by a command, would count as this turn's work and go with it on undo.
        The next ``capture`` records it underneath the turn. A turn that captures nothing leaves
        the session's newest checkpoint, and with it what can be undone, as it was.

        A turn whose engine was ended saved nothing. What it wrote (``note_touched``) is not
        somebody else's: files that nobody changed since keep the start they had, so undoing the
        turn that goes on from there takes back both.
        """

        session = _validate_session_id(session_id)
        first, made_now = self._first_checkpoint(session)
        with self._lock:
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                owner = self._lineage_owner_locked(db, session)
                self._turn_starts.pop(owner, None)
                head = self._head_locked(db, owner)
                start: _TurnStart | None = None
                assert head is not None
                unsaved = self._read_open_turn(owner, head)
                if not made_now or head.checkpoint_id != first.checkpoint_id:
                    start = self._turn_start_locked(owner, head, unsaved)
                    if start is not None:
                        self._turn_starts[owner] = start
                open_turn = _OpenTurn(
                    owner=owner,
                    head_id=head.checkpoint_id,
                    tree_oid=start.tree_oid if start is not None else None,
                    non_revertible_paths=(
                        start.staged.non_revertible_paths
                        if start is not None
                        else head.non_revertible_paths
                    ),
                    touched=unsaved.touched if unsaved is not None else {},
                )
                self._write_open_turn(open_turn)
                self._open_turns[session] = open_turn
                db.commit()

    def note_touched(self, session_id: str, paths: Iterable[str]) -> None:
        """Remember what the turn under way changed, in case it never gets to ``capture``."""

        session = _validate_session_id(session_id)
        with self._lock:
            open_turn = self._open_turns.get(session)
            if open_turn is None:
                return
            touched = dict(open_turn.touched)
            for raw in paths:
                named = raw.replace("\\", "/").strip("/")
                for path in {named, _own_name(self.workspace_root, named)}:
                    if path and not _is_folder(self.workspace_root / path):
                        touched[path] = self._size_and_time(path)
            if touched == open_turn.touched:
                return
            open_turn = replace(open_turn, touched=touched)
            self._write_open_turn(open_turn)
            self._open_turns[session] = open_turn

    def _size_and_time(self, rel_path: str) -> list[int] | None:
        try:
            found = os.lstat(self.workspace_root / rel_path)
        except (OSError, ValueError):  # Gone, or a name no file can have.
            return None
        return [found.st_size, found.st_mtime_ns]

    def _left_by_turn(self, touched: dict[str, list[int] | None]) -> Callable[[str], bool]:
        """Whether the file Git names is still as the turn that ``touched`` it left it.

        A Mac finds a file by either Unicode form of its name and in any letter case, and Git lists
        it by one of them. So a file is known by itself, and one that is gone by its name.
        """

        one_spelling = self._one_spelling()
        files: set[tuple[int, int] | str] = set()
        gone: set[str] = set()
        for path, left in touched.items():
            if self._size_and_time(path) != left:
                continue
            if (file := self._file_itself(path, one_spelling)) is not None:
                files.add(file)
            else:
                gone.add(one_spelling(path))
        # A folder that is gone stands for the files it held.
        gone_folders = tuple(f"{path}/" for path in gone)

        def as_left(path: str) -> bool:
            if (file := self._file_itself(path, one_spelling)) is not None:
                return file in files
            name = one_spelling(path)
            return name in gone or name.startswith(gone_folders)

        return as_left

    def _one_spelling(self) -> Callable[[str], str]:
        """Turns the names this disk takes for the same file into one."""

        ignores_capitals = _disk_ignores_capitals(self.workspace_root)

        def spelled(path: str) -> str:
            name = unicodedata.normalize("NFC", path)
            return name.casefold() if ignores_capitals else name

        return spelled

    def _file_itself(
        self, rel_path: str, one_spelling: Callable[[str], str]
    ) -> tuple[int, int] | str | None:
        """What a file is known by; ``None`` when it is gone."""

        try:
            found = os.lstat(self.workspace_root / rel_path)
        except (OSError, ValueError):
            return None
        # Some shared and network drives give every file the number 0: there only the name tells.
        return (found.st_dev, found.st_ino) if found.st_ino else one_spelling(rel_path)

    def _open_turn_path(self, owner: str) -> Path:
        return self.storage_dir / "open-turns" / f"{_session_key(owner)}.json"

    def _write_open_turn(self, open_turn: _OpenTurn) -> None:
        payload = {
            "head": open_turn.head_id,
            "tree": open_turn.tree_oid,
            "non_revertible": list(open_turn.non_revertible_paths),
            "touched": open_turn.touched,
        }
        # Without this note the turn is saved and undone as usual. Only a turn that never gets that
        # far needs it, so a note that can't be written (a full disk, a file held on Windows) stops
        # nothing.
        with suppress(OSError):
            _atomic_write(
                self._open_turn_path(open_turn.owner),
                json.dumps(payload).encode("ascii"),
                mode=None,
            )

    def _read_open_turn(self, owner: str, head: Checkpoint) -> _OpenTurn | None:
        """The session's last turn, if it changed files and was never saved."""

        try:
            saved = json.loads(self._open_turn_path(owner).read_bytes())
            tree, touched = saved["tree"], saved["touched"]
            # Every checkpoint moves the head: what was open before it is saved or undone since.
            if saved["head"] != head.checkpoint_id or not touched:
                return None
            if tree is not None and self._git(["cat-file", "-e", tree], check=False).returncode:
                return None
            return _OpenTurn(
                owner=owner,
                head_id=head.checkpoint_id,
                tree_oid=tree,
                non_revertible_paths=tuple(sorted(_metadata_path_set(saved["non_revertible"]))),
                touched=dict(touched),
            )
        except (OSError, ValueError, KeyError, TypeError, ChangeLedgerError):
            # None was kept, or it was cut short: the turn starts from the present state.
            return None

    def _turn_start_locked(
        self, session_id: str, head: Checkpoint, unsaved: _OpenTurn | None
    ) -> _TurnStart | None:
        env = self._session_git_env(session_id)
        base_oid, base_non_revertible = head.commit_oid, head.non_revertible_paths
        if unsaved is not None and unsaved.tree_oid is not None:
            base_oid, base_non_revertible = unsaved.tree_oid, unsaved.non_revertible_paths
        self._read_tree(base_oid, env=env)
        # Looks at each file once, several at a time, and remembers what it found unchanged. The
        # store has no branch checked out, so every saved file is also listed as new: ``XY path``,
        # where only Y tells whether the project differs from what is saved.
        listed = self._git(
            [
                *("status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"),
                "--ignore-submodules=all",
            ],
            env=env,
            check=True,
        ).stdout
        protected = set(base_non_revertible)
        as_the_turn_left_it = self._left_by_turn(unsaved.touched if unsaved is not None else {})
        drifted = sorted(
            path
            for path in {
                _decode_git_path(part[3:])
                for part in listed.split(b"\0")
                if part and part[1:2] != b" "
            }
            # A folder here is a repository inside the project. Checkpoints never restore those.
            if not path.endswith("/")
            and not _is_folder(self.workspace_root / path)
            and not _path_is_non_revertible(path, protected)
            and not as_the_turn_left_it(path)
        )
        if not drifted and base_oid == head.commit_oid:
            return None
        try:
            staged = self._stage_workspace(
                env=env,
                paths=tuple(drifted),
                inherited_non_revertible=base_non_revertible,
                require_every_path=False,
            )
        except _TooMuchLeftOut:
            # Thousands of files came in since the last turn (photos copied in, an install without
            # a .gitignore). They stay out of every later start too, so raising here would end undo
            # for the rest of the chat. The turn goes on without a start of its own: its checkpoint
            # holds the files it changes, as before turn starts existed.
            _logger.warning(
                "Turn start skipped: %d changed files leave more out than a restore point can name.",
                len(drifted),
            )
            return None
        tree_oid = self._write_tree(env=env)
        head_tree = self._git(["rev-parse", f"{head.commit_oid}^{{tree}}"], check=True).stdout
        if tree_oid == head_tree.decode("ascii").strip() and set(
            staged.non_revertible_paths
        ) == set(head.non_revertible_paths):
            return None
        return _TurnStart(tree_oid=tree_oid, staged=staged)

    def capture(
        self,
        session_id: str,
        *,
        turn_id: str | None,
        step_id: str | None = None,
        kind: str = "turn",
        message: str = "",
        paths: Iterable[str],
    ) -> Checkpoint:
        session = _validate_session_id(session_id)
        normalized_kind = str(kind or "").strip().lower()
        if normalized_kind not in _KINDS:
            raise ChangeLedgerError("Unsupported checkpoint kind.")
        scoped_paths = _with_own_names(
            self.workspace_root, _normalize_scope_paths(self.workspace_root, paths)
        )
        with self._lock:
            self._reconcile_storage(session_id=session)
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            owner = self._lineage_owner_locked(db, session)
            result = self._capture_locked(
                db,
                session_id=owner,
                turn_id=_bounded_label(turn_id),
                step_id=_bounded_label(step_id),
                kind=normalized_kind,
                message=_bounded_message(message),
                paths=scoped_paths,
                turn_start=self._turn_starts.get(owner),
            )
            db.commit()
            # Kept until here: a capture that failed is tried again with the same start.
            self._turn_starts.pop(owner, None)
            return result

    def _begin_telling_apart(self, session: str, turn: TurnFiles) -> bool:
        """Take the state the turn started from as the one an undo goes back to."""
        if turn.before is not None:
            return True
        with self._lock:
            with self._connect() as db:
                owner = self._lineage_owner_locked(db, session)
                head = self._head_locked(db, owner)
            if head is None:
                return False
            turn.before = self._turn_starts.get(owner) or _TurnStart(
                tree_oid=self._tree_oid(head),
                staged=_StageResult((), head.non_revertible_paths),
            )
            open_turn = self._open_turns.get(session)
        turn.saved = self._tree_files(turn.before.tree_oid)
        one_spelling = self._one_spelling()
        turn.names = {one_spelling(path): path for path in turn.saved}
        if open_turn is not None and open_turn.touched:
            # What a reply wrote that was cut off is Alysis's too, unless someone changed it since.
            turn.left_before = self._left_by_turn(open_turn.touched)
            for path in self._own_files(turn, open_turn.touched):
                if turn.left_before(path):
                    turn.left.setdefault(path, self._state_now(path))
        return True

    def _own_files(self, turn: TurnFiles, paths: Iterable[str]) -> set[str]:
        """The files of the project that a step named. A folder stands for its files."""
        one_spelling = self._one_spelling()
        named: set[str] = set()
        gone: set[str] = set()
        folders: set[str] = set()
        for path in _with_own_names(
            self.workspace_root, _normalize_scope_paths(self.workspace_root, paths)
        ):
            path = path if path in turn.saved else turn.names.get(one_spelling(path), path)
            named.add(path)
            place = _safe_workspace_path(self.workspace_root, path)
            if not os.path.lexists(place):
                gone.add(path)
            elif not place.is_symlink() and not place.is_file():
                folders.add(path)
        if inside := gone | folders:
            named.update(name for name in turn.saved if not inside.isdisjoint(_folders_above(name)))
        if folders:
            named |= self._present_files(tuple(sorted(folders)))
        return named

    def save_outside_changes(
        self,
        session_id: str,
        turn: TurnFiles,
        *,
        paths: Iterable[str] | None = None,
        project: dict[str, tuple[int, int]] | None = None,
    ) -> None:
        """Save what others changed since the last checkpoint, before Alysis's next step.

        An undo of Alysis's changes goes back to this. It becomes a checkpoint only together
        with them. ``paths`` are the files the step is about. ``project`` is the size and the
        newest time of every file, from a caller that has just looked. Without either, the
        whole project is looked at, for a second at most.
        """
        session = _validate_session_id(session_id)
        if not self._begin_telling_apart(session, turn):
            return
        looked_at = time.time_ns()
        turn.command_runs = project is not None
        if paths is not None:
            one_spelling = self._one_spelling()
            named = [
                path if path in turn.saved else turn.names.get(one_spelling(path), path)
                for path in _with_own_names(
                    self.workspace_root, _normalize_scope_paths(self.workspace_root, paths)
                )
            ]
            self._save_changed(turn, named)
            turn.named.update(dict.fromkeys(named, looked_at))
            return
        if project is None and not turn.too_large and turn.look_seconds < _LOOK_SECONDS_IN_TOTAL:
            project = self._look_at_project(turn)
        if project is None:
            turn.too_large = True
            self._save_changed(turn, turn.left.keys() | turn.named.keys())
            return
        last_look = turn.looked_at or self._baseline_time(session)
        unchanged_before = last_look - _FILE_TIME_SLACK_NS
        maybe_changed = {path for path in turn.saved if path not in project}
        for path, (size, newest) in project.items():
            if size != turn.saved.get(path, ("", "", -1))[2] or newest >= unchanged_before:
                maybe_changed.add(path)
        self._save_changed(turn, maybe_changed)
        turn.looked_at = looked_at

    def _look_at_project(self, turn: TurnFiles) -> dict[str, tuple[int, int]] | None:
        """The size and the newest time of every file. None when that takes too long."""
        started = time.monotonic()
        try:
            present = self._present_files(limit=PatientLimit(_LOOK_SECONDS, _LOOK_SECONDS))
        except ChangeLedgerBusyError:
            return None
        files: dict[str, tuple[int, int]] = {}
        for path in turn.saved.keys() | present:
            if time.monotonic() - started > _LOOK_SECONDS:
                return None
            with suppress(OSError):
                found = os.lstat(self.workspace_root / path)
                files[path] = found.st_size, max(found.st_mtime_ns, found.st_ctime_ns)
        turn.look_seconds += time.monotonic() - started
        return files

    def _save_changed(self, turn: TurnFiles, paths: Iterable[str]) -> None:
        """Save those of ``paths`` that are neither as Alysis left them nor as they were saved."""
        assert turn.before is not None
        protected = set(turn.before.staged.non_revertible_paths)
        candidates = [
            path
            for path in sorted(paths)
            if path not in turn.shared
            and path not in turn.never_saved
            and not path.endswith("/")
            and not _is_runtime_or_sensitive(path)
            and not _path_is_non_revertible(path, protected)
        ]
        unknown = [path for path in candidates if path not in turn.saved and path not in turn.left]
        turn.never_saved |= self._ignored(unknown)
        found: dict[str, tuple[str, str] | None] = {}
        linked_folders: dict[str, bool] = {}
        for path in candidates:
            if path in turn.never_saved:
                continue
            behind_link = self._is_behind_link(path, linked_folders)
            identity = None if behind_link else self._state_now(path)
            report_progress()
            if path in turn.left:
                if identity != turn.left[path]:
                    turn.shared.add(path)
            elif identity != (turn.saved[path][:2] if path in turn.saved else None):
                if turn.left_before is not None and turn.left_before(path):
                    turn.left[path] = identity
                else:
                    found[path] = identity
        turn.others_worked_on.update(found)
        while found:
            try:
                staged = self._stage_outside(turn.before, tuple(found))
            except StaleWorkspaceError:
                # Someone is writing to a file right now. The others can still be saved.
                moving = {path for path in found if self._state_now(path) != found[path]}
                moving = moving or set(found)
                turn.shared |= moving
                found = {path: found[path] for path in found if path not in moving}
                continue
            turn.before = staged
            for path in found:
                turn.saved.pop(path, None)
            turn.saved.update(self._tree_files(staged.tree_oid, tuple(found)))
            turn.never_saved |= {
                path for path in found if found[path] is not None and path not in turn.saved
            }
            # A file that no longer fits the limits is still saved as it was before. An undo
            # must not go back to that.
            turn.shared |= {
                path
                for path, identity in found.items()
                if path in turn.saved and turn.saved[path][:2] != identity
            }
            break

    def _ignored(self, paths: list[str]) -> set[str]:
        """Those of ``paths`` that a checkpoint leaves out by the ignore rules."""
        if not paths:
            return set()
        raw = self._git(
            ["check-ignore", "--no-index", "-z", "--stdin"],
            input_bytes=check_ignore_input(paths),
            check=False,
        )
        return check_ignore_output(raw.stdout, paths)

    def note_left(self, session_id: str, turn: TurnFiles, paths: Iterable[str]) -> None:
        """Note how a step of Alysis left the files it changed. A folder stands for its files.

        A command's step brings along whatever changed while it ran. What another chat of the
        project wrote meanwhile is that chat's.
        """
        session = _validate_session_id(session_id)
        left = self._own_files(turn, paths)
        if turn.too_large:
            turn.shared |= left - turn.left.keys() - turn.named.keys()
        now = {path: self._state_now(path) for path in left}
        named = {
            path: identity
            for path, identity in now.items()
            if any(name in turn.named for name in (path, *_folders_above(path)))
        }
        others = self._exchange_steps(session, look_for=now, note=named)
        for path, identity in now.items():
            last_look = max(turn.looked_at, turn.named.get(path, 0))
            for at, theirs in others.get(path, ()):
                if theirs == identity and at >= last_look - _FILE_TIME_SLACK_NS:
                    break
                if at >= last_look:
                    turn.shared.add(path)
            else:
                turn.left[path] = identity
                if path in others:
                    turn.others_worked_on.add(path)
                if turn.command_runs and path not in named:
                    turn.during_commands[path] = (
                        turn.during_commands.get(path, False)
                        or time.time_ns() - turn.looked_at > _BRIEF_COMMAND_NS
                    )

    def _finish_restore_locked(self, db: sqlite3.Connection) -> None:
        """Forget the pending restore and let captures that read files during it notice it.

        Done before the commit, since another engine can start its own restore right after it.
        If this engine ends in between, the checkpoint is recovered from its ref.
        """
        self.pending_operation_path.unlink(missing_ok=True)
        db.execute(
            "INSERT INTO ledger_schema(key, value) VALUES ('workspace_restores', '1') "
            "ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"
        )

    def _note_restored(self, session: str, paths: Iterable[str]) -> None:
        """An undo or redo, too, is no change of a command that another chat is running."""
        with suppress(ChangeLedgerError):
            restored = {path: self._worktree_identity(path) for path in paths}
            self._exchange_steps(session, look_for=(), note=restored)

    def _exchange_steps(
        self,
        session: str,
        *,
        look_for: Iterable[str],
        note: dict[str, tuple[str, str] | None],
    ) -> dict[str, list[tuple[int, tuple[str, str] | None]]]:
        """Note the files this chat's steps named, and find what other chats noted.

        For each file: when another chat noted it, and how that left the file.
        """
        at = time.time_ns()
        others: dict[str, list[tuple[int, tuple[str, str] | None]]] = {}
        with self._connect() as db:
            for path in look_for:
                for row in db.execute(
                    "SELECT at, mode, oid FROM chat_steps WHERE path = ? AND session_id != ?",
                    (path, session),
                ):
                    identity = (row["mode"], row["oid"]) if row["mode"] else None
                    others.setdefault(path, []).append((int(row["at"]), identity))
            if note:
                db.execute("DELETE FROM chat_steps WHERE at < ?", (at - _STEP_NOTES_KEPT_NS,))
                db.executemany(
                    "INSERT OR REPLACE INTO chat_steps(path, session_id, at, mode, oid) "
                    "VALUES (?, ?, ?, ?, ?)",
                    [(path, session, at, *(found or ("", ""))) for path, found in note.items()],
                )
                db.commit()
        return others

    def _stage_outside(self, before: _TurnStart, paths: tuple[str, ...]) -> _TurnStart:
        with self._private_index() as env:
            self._read_tree(before.tree_oid, env=env)
            staged = self._stage_workspace(
                env=env,
                paths=paths,
                inherited_non_revertible=before.staged.non_revertible_paths,
            )
            return _TurnStart(tree_oid=self._write_tree(env=env), staged=staged)

    def capture_turn(
        self, session_id: str, turn: TurnFiles, *, turn_id: str | None, message: str = ""
    ) -> Checkpoint | None:
        """Save what Alysis changed for one message, or None when it left every file as it was.

        Files that others changed on top of that are left out, so an undo never touches them.
        """
        session = _validate_session_id(session_id)
        with self._lock:
            self._reconcile_storage(session_id=session)
        self._begin_telling_apart(session, turn)
        turn.shared.update(
            path for path, left in turn.left.items() if self._state_now(path) != left
        )
        left_out = turn.shared & turn.left.keys()
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            owner = self._lineage_owner_locked(db, session)
            head = self._head_locked(db, owner)
            before = turn.before if head is not None else None
            tree_oid, staged = self._stage_locked(
                owner,
                before,
                paths=tuple(sorted(turn.left.keys() - turn.shared)),
                require_every_path=True,
                left_out=left_out,
            )
            if before is not None and not left_out and tree_oid == before.tree_oid:
                turn.nothing_changed = True
                return None
            result = self._save_staged_locked(
                db,
                session_id=owner,
                head=head,
                turn_start=(
                    before
                    if before is not None
                    and head is not None
                    and before.tree_oid != self._tree_oid(head)
                    else None
                ),
                tree_oid=tree_oid,
                staged=staged,
                turn_id=_bounded_label(turn_id),
                step_id=None,
                kind="turn",
                message=_bounded_message(message),
            )
            db.commit()
            self._turn_starts.pop(owner, None)
        self._note_changed_during_commands(result, turn)
        return result

    def _note_changed_during_commands(self, checkpoint: Checkpoint, turn: TurnFiles) -> None:
        rows = [
            (
                checkpoint.checkpoint_id,
                record.path,
                turn.during_commands[record.path] or record.path in turn.others_worked_on,
            )
            for record in checkpoint.changes
            if record.path in turn.during_commands
        ]
        if rows:
            with self._connect() as db:
                db.executemany(
                    "INSERT OR REPLACE INTO changed_during_commands"
                    "(checkpoint_id, path, maybe_others) VALUES (?, ?, ?)",
                    rows,
                )
                db.commit()

    def changed_during_commands(self, checkpoint: Checkpoint) -> dict[str, bool]:
        """The files that changed while a command of Alysis ran, and that no other step named.

        True: someone else may well have made the change, since the command took a while or
        others worked on the file during the same message.
        """
        with self._connect() as db:
            rows = db.execute(
                "SELECT path, maybe_others FROM changed_during_commands WHERE checkpoint_id = ?",
                (self._original(checkpoint).checkpoint_id,),
            ).fetchall()
        changed = {record.path for record in checkpoint.changes}
        return {row["path"]: bool(row["maybe_others"]) for row in rows if row["path"] in changed}

    def edited_since(self, checkpoint: Checkpoint) -> list[str]:
        """The files of a checkpoint that are no longer as it holds them."""
        return [
            path
            for path in _record_paths(checkpoint.changes)
            if self._worktree_identity(path) != self._tree_identity(checkpoint.commit_oid, path)
        ]

    def _original(self, checkpoint: Checkpoint) -> Checkpoint:
        while checkpoint.redoes_id is not None:
            checkpoint = self.get(checkpoint.redoes_id)
        return checkpoint

    def files_left_out(self, checkpoint: Checkpoint) -> LeftOut:
        """The files Alysis changed that an undo of this checkpoint leaves as they are.

        Ignored files are left out as well, but nobody expects them back.
        """
        checkpoint = self._original(checkpoint)
        saved = set(_record_paths(checkpoint.changes))
        scope = tuple(
            path
            for path in checkpoint.omitted_paths
            if path not in saved and not _is_runtime_or_sensitive(path)
        )
        repositories = [
            path.rstrip("/")
            for path in scope
            if path.endswith("/") and os.path.lexists(self.workspace_root / path / ".git")
        ]
        scope = tuple(path for path in scope if not path.endswith("/"))
        if not scope or checkpoint.parent_id is None:
            return LeftOut(repositories=repositories)
        others = set(self._tree_files(self.get(checkpoint.parent_id).commit_oid, scope))
        too_large: set[str] = set()
        for path in self._present_files(scope):
            with suppress(OSError):
                size = os.lstat(self.workspace_root / path).st_size
                (others if size <= self.max_file_bytes else too_large).add(path)
        return LeftOut(
            sorted((others - too_large).intersection(scope)),
            sorted(too_large.intersection(scope)),
            repositories,
        )

    def _baseline_time(self, session: str) -> int:
        """When this chat's first checkpoint was saved, or 0."""
        with self._connect() as db:
            row = db.execute(
                "SELECT created_at FROM checkpoints WHERE session_id = ? ORDER BY sequence LIMIT 1",
                (self._lineage_owner_locked(db, session),),
            ).fetchone()
        return int(datetime.fromisoformat(row["created_at"]).timestamp() * 1e9) if row else 0

    def _tree_files(
        self, tree_oid: str, scope: tuple[str, ...] | None = None
    ) -> dict[str, tuple[str, str, int]]:
        """The files a saved tree holds: mode, object and size of each."""
        files: dict[str, tuple[str, str, int]] = {}
        for batch in [[]] if scope is None else _batches(list(scope)):
            raw = self._git(["ls-tree", "-r", "-z", "-l", tree_oid, "--", *batch], check=True)
            for entry in filter(None, raw.stdout.split(b"\0")):
                header, _separator, name = entry.partition(b"\t")
                mode, _kind, oid, size = header.decode("ascii").split()
                files[_decode_git_path(name)] = mode, oid, int(size) if size != "-" else -1
        return files

    def _present_files(
        self, scope: tuple[str, ...] | None = None, *, limit: PatientLimit | None = None
    ) -> set[str]:
        """The files in the project that a checkpoint may hold."""
        files: set[str] = set()
        with self._private_index() as env:
            for batch in [[]] if scope is None else _batches(list(scope)):
                raw = self._git(
                    ["ls-files", "-o", "--exclude-standard", "-z", "--", *batch],
                    env=env,
                    check=True,
                    limit=limit,
                )
                files.update(_decode_git_path(name) for name in raw.stdout.split(b"\0") if name)
        return files

    def _tree_oid(self, checkpoint: Checkpoint) -> str:
        tree = self._git(["rev-parse", f"{checkpoint.commit_oid}^{{tree}}"], check=True)
        return tree.stdout.decode().strip()

    def list(self, session_id: str, *, limit: int = 100) -> tuple[Checkpoint, ...]:
        session = _validate_session_id(session_id)
        count = min(500, max(1, int(limit)))
        with self._lock:
            self._reconcile_storage(session_id=session)
        with self._connect() as db:
            owner = self._lineage_owner_locked(db, session)
            rows = db.execute(
                "SELECT * FROM checkpoints WHERE session_id = ? AND kind != ? "
                "ORDER BY sequence DESC LIMIT ?",
                (owner, _TURN_START_KIND, count),
            ).fetchall()
        return tuple(self._checkpoint_from_row(row) for row in rows)

    def head(self, session_id: str) -> Checkpoint | None:
        session = _validate_session_id(session_id)
        with self._lock:
            self._reconcile_storage(session_id=session)
        with self._connect() as db:
            owner = self._lineage_owner_locked(db, session)
            return self._head_locked(db, owner)

    def diff(
        self,
        session_id: str,
        checkpoint_id: str,
        *,
        max_bytes: int = _MAX_DIFF_BYTES,
    ) -> dict[str, Any]:
        checkpoint = self.get_for_session(session_id, checkpoint_id)
        if checkpoint.parent_id is None:
            args = ["show", "--format=", "--binary", checkpoint.commit_oid]
        else:
            parent = self.get_for_session(session_id, checkpoint.parent_id)
            args = ["diff", "--binary", "--no-ext-diff", parent.commit_oid, checkpoint.commit_oid]
        raw = self._git(args, check=True).stdout
        cap = min(16 * 1024 * 1024, max(1024, int(max_bytes)))
        truncated = len(raw) > cap
        visible = raw[:cap]
        return {
            "checkpoint_id": checkpoint.checkpoint_id,
            "diff": visible.decode("utf-8", errors="replace"),
            "truncated": truncated,
            "original_bytes": len(raw),
            "changes": [record.__dict__ for record in checkpoint.changes],
        }

    def get(self, checkpoint_id: str) -> Checkpoint:
        clean = str(checkpoint_id or "").strip()
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id = ?", (clean,)
            ).fetchone()
        if row is None:
            raise ChangeLedgerError("Checkpoint was not found.")
        return self._checkpoint_from_row(row)

    def get_for_session(self, session_id: str, checkpoint_id: str) -> Checkpoint:
        session = _validate_session_id(session_id)
        clean = str(checkpoint_id or "").strip()
        with self._lock:
            self._reconcile_storage(session_id=session)
        with self._connect() as db:
            owner = self._lineage_owner_locked(db, session)
            row = db.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id = ? AND session_id = ?",
                (clean, owner),
            ).fetchone()
        if row is None:
            raise ChangeLedgerError("Checkpoint was not found for this session.")
        return self._checkpoint_from_row(row)

    def adopt_session(self, session_id: str, source_session_id: str) -> str | None:
        """Bind a fresh session to an existing durable checkpoint lineage.

        The binding is explicit, durable, and one-way. A session that already
        captured a turn cannot silently exchange its history for another one.
        Repeating the same adoption is idempotent.
        """

        session = _validate_session_id(session_id)
        source = _validate_session_id(source_session_id)
        with self._lock:
            self._reconcile_storage(session_id=source)
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                source_owner = self._lineage_owner_locked(db, source)
                source_head = self._head_locked(db, source_owner)
                if source_head is None:
                    db.commit()
                    return None

                alias = db.execute(
                    "SELECT owner_session_id FROM session_lineages WHERE session_id = ?",
                    (session,),
                ).fetchone()
                if alias is not None:
                    existing_owner = self._lineage_owner_locked(db, session)
                    if existing_owner != source_owner:
                        raise ChangeLedgerError(
                            "Session is already bound to a different checkpoint lineage."
                        )
                    db.commit()
                    return source_owner

                if session == source_owner:
                    db.commit()
                    return source_owner

                own_rows = db.execute(
                    "SELECT kind, parent_id FROM checkpoints WHERE session_id = ? "
                    "ORDER BY sequence ASC",
                    (session,),
                ).fetchall()
                if own_rows and not (
                    len(own_rows) == 1
                    and own_rows[0]["kind"] == "baseline"
                    and own_rows[0]["parent_id"] is None
                ):
                    raise ChangeLedgerError(
                        "Session already has checkpoint history and cannot adopt another lineage."
                    )
                db.execute(
                    "INSERT INTO session_lineages(session_id, owner_session_id) VALUES (?, ?)",
                    (session, source_owner),
                )
                db.commit()
                return source_owner

    def revert(
        self, session_id: str, checkpoint_id: str, *, only: Iterable[str] | None = None
    ) -> Checkpoint:
        """Undo a checkpoint, or ``only`` some of its files."""
        session = _validate_session_id(session_id)
        with self._lock:
            self._reconcile_storage(session_id=session)
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            owner = self._lineage_owner_locked(db, session)
            target = self._checkpoint_locked(db, checkpoint_id)
            head = self._head_locked(db, owner)
            if (
                target.session_id != owner
                or head is None
                or head.checkpoint_id != target.checkpoint_id
            ):
                raise ChangeLedgerError(
                    "Only the current session checkpoint can be reverted safely."
                )
            if target.parent_id is None:
                raise ChangeLedgerError("The initial workspace baseline cannot be reverted.")
            parent = self._checkpoint_locked(db, target.parent_id)
            paths = _record_paths(_chosen_records(target.changes, only))
            self._require_paths_revertible(paths, target, parent)
            self._require_paths_match(target.commit_oid, paths, restore_oid=parent.commit_oid)
            pending = self._pending_restore_payload(
                session_id=owner,
                action="revert",
                source=target,
                restore_oid=parent.commit_oid,
                paths=paths,
                turn_id=target.turn_id,
                step_id=target.step_id,
                kind="revert",
                message=f"Revert {target.checkpoint_id}",
                reverts_id=target.checkpoint_id,
            )
            self._write_pending_operation(pending)
            self._restore_paths(parent.commit_oid, paths, rollback_oid=target.commit_oid)
            result = self._capture_locked(
                db,
                session_id=owner,
                turn_id=target.turn_id,
                step_id=target.step_id,
                kind="revert",
                message=f"Revert {target.checkpoint_id}",
                reverts_id=target.checkpoint_id,
                paths=paths,
                checkpoint_id=str(pending["checkpoint_id"]),
            )
            self._finish_restore_locked(db)
            db.commit()
        self._note_restored(session, paths)
        return result

    def redo(
        self,
        session_id: str,
        *,
        expected_checkpoint_id: str | None = None,
        only: Iterable[str] | None = None,
    ) -> Checkpoint:
        """Take back the undo that is the current checkpoint, or ``only`` some of its files."""
        session = _validate_session_id(session_id)
        with self._lock:
            self._reconcile_storage(session_id=session)
        with self._lock, self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            owner = self._lineage_owner_locked(db, session)
            head = self._head_locked(db, owner)
            if head is None or head.kind != "revert" or not head.reverts_id:
                raise ChangeLedgerError("The current checkpoint is not redoable.")
            if expected_checkpoint_id is not None and head.checkpoint_id != expected_checkpoint_id:
                raise ChangeLedgerError("The reviewed checkpoint is no longer current.")
            original = self._checkpoint_locked(db, head.reverts_id)
            # An undo may have covered some of the files only.
            paths = _record_paths(_chosen_records(head.changes, only))
            self._require_paths_revertible(paths, original, head)
            self._require_paths_match(head.commit_oid, paths, restore_oid=original.commit_oid)
            pending = self._pending_restore_payload(
                session_id=owner,
                action="redo",
                source=head,
                restore_oid=original.commit_oid,
                paths=paths,
                turn_id=original.turn_id,
                step_id=original.step_id,
                kind="redo",
                message=f"Redo {original.checkpoint_id}",
                redoes_id=original.checkpoint_id,
            )
            self._write_pending_operation(pending)
            self._restore_paths(original.commit_oid, paths, rollback_oid=head.commit_oid)
            result = self._capture_locked(
                db,
                session_id=owner,
                turn_id=original.turn_id,
                step_id=original.step_id,
                kind="redo",
                message=f"Redo {original.checkpoint_id}",
                redoes_id=original.checkpoint_id,
                paths=paths,
                checkpoint_id=str(pending["checkpoint_id"]),
            )
            self._finish_restore_locked(db)
            db.commit()
        self._note_restored(session, paths)
        return result

    def create_branch(self, session_id: str, name: str, checkpoint_id: str) -> str:
        checkpoint = self.get_for_session(session_id, checkpoint_id)
        clean = re.sub(r"[^A-Za-z0-9._/-]+", "-", str(name or "").strip()).strip("-./")
        if not clean or len(clean) > 120 or ".." in clean or clean.endswith(".lock"):
            raise ChangeLedgerError("Invalid checkpoint branch name.")
        ref = f"refs/heads/checkpoints/{clean}"
        self._git(["check-ref-format", ref], check=True)
        self._git(["update-ref", ref, checkpoint.commit_oid], check=True)
        return ref

    def _initialize(self) -> None:
        # Windows process creation rejects an oversized working directory.
        # Below it, Git uses a short relative GIT_DIR plus longpaths for objects.
        if os.name == "nt" and len(os.fspath(self.storage_dir)) >= 260:
            raise ChangeLedgerError(
                "Windows Git checkpoint storage path is too long. "
                "Choose a shorter Alysis data directory before making changes."
            )
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.index_dir.mkdir(parents=True, exist_ok=True)
        with self._only_one_sets_up():
            if not self.database_path.exists():
                with self._connect():
                    pass  # The switch to WAL is refused, not waited for, while others open it too.
            self._remove_abandoned_scratch()
            self._object_hash_name = self._open_object_store()
            # Windows refuses to replace a file while another engine reads it.
            info_dir = self.git_dir / "info"
            info_dir.mkdir(parents=True, exist_ok=True)
            for name, text in (("exclude", _EXCLUDES), ("attributes", _ATTRIBUTES)):
                path = info_dir / name
                if not path.exists() or path.read_text(encoding="utf-8") != text:
                    _atomic_write(path, text.encode("utf-8"), mode=None)
        if self._object_hash_name not in {"sha1", "sha256"}:
            raise ChangeLedgerError("Unsupported checkpoint Git object format.")
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS checkpoints (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    checkpoint_id TEXT NOT NULL UNIQUE,
                    session_id TEXT NOT NULL,
                    turn_id TEXT,
                    step_id TEXT,
                    parent_id TEXT,
                    commit_oid TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    message TEXT NOT NULL,
                    changes_json TEXT NOT NULL,
                    omitted_json TEXT NOT NULL,
                    non_revertible_json TEXT NOT NULL DEFAULT '[]',
                    reverts_id TEXT,
                    redoes_id TEXT
                );
                CREATE INDEX IF NOT EXISTS checkpoint_session_sequence
                    ON checkpoints(session_id, sequence DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS checkpoint_commit_oid
                    ON checkpoints(commit_oid);
                CREATE TABLE IF NOT EXISTS session_heads (
                    session_id TEXT PRIMARY KEY,
                    checkpoint_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_lineages (
                    session_id TEXT PRIMARY KEY,
                    owner_session_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS chat_steps (
                    path TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    at INTEGER NOT NULL,
                    mode TEXT NOT NULL,
                    oid TEXT NOT NULL,
                    PRIMARY KEY (path, session_id)
                );
                CREATE TABLE IF NOT EXISTS changed_during_commands (
                    checkpoint_id TEXT NOT NULL,
                    path TEXT NOT NULL,
                    maybe_others INTEGER NOT NULL,
                    PRIMARY KEY (checkpoint_id, path)
                );
                CREATE TABLE IF NOT EXISTS ledger_schema (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                """
            )
            columns = {
                str(row["name"]) for row in db.execute("PRAGMA table_info(checkpoints)").fetchall()
            }
            added_non_revertible_column = "non_revertible_json" not in columns
            if added_non_revertible_column:
                db.execute(
                    "ALTER TABLE checkpoints ADD COLUMN non_revertible_json "
                    "TEXT NOT NULL DEFAULT '[]'"
                )
            schema_row = db.execute(
                "SELECT value FROM ledger_schema WHERE key = 'omission_safety_version'"
            ).fetchone()
            migration_required = schema_row is None or str(schema_row["value"]) != "2"
            self._backfill_non_revertible_metadata_locked(
                db,
                migration_required=migration_required,
            )
            db.execute(
                "INSERT INTO ledger_schema(key, value) VALUES ('omission_safety_version', '2') "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            )
            db.commit()
            self._forget_converted_indexes(db)
        self._reconcile_storage()

    @contextmanager
    def _only_one_sets_up(self) -> Iterator[None]:
        """Two chats can make their first change in a project at the same moment, each in its own
        engine. The second waits until the store is whole instead of using one that is half made."""

        with open(self.storage_dir / "setup.lock", "a+b") as handle:
            try:
                acquire_file_lock(handle)
            except OSError:
                raise ChangeLedgerError(_BUSY_MESSAGE) from None
            try:
                yield
            finally:
                release_file_lock(handle)

    def _open_object_store(self) -> str:
        """The object format of ``objects.git``, which is made first when there is none.

        A ``git init`` that was ended halfway leaves a folder that Git does not take for a
        repository. It is made again, only while nothing was ever saved in it.
        """
        show_format = ["rev-parse", "--show-object-format"]
        # Each Git start takes long on a slow computer: none for a folder that isn't there.
        found = self._run_git(show_format) if self.git_dir.exists() else None
        if found is None or found.returncode != 0:
            try:
                with self._connect() as db:
                    self._require_no_saved_objects(db)
                if self.git_dir.exists():
                    shutil.rmtree(self.git_dir)
            except OSError:
                raise ChangeLedgerError(
                    "Unable to initialize external checkpoint storage."
                ) from None
            self._run_git(["init", "--bare", "--quiet"])
            found = self._run_git(show_format)
        if found.returncode != 0:
            raise ChangeLedgerError("Unable to initialize external checkpoint storage.")
        return found.stdout.decode().strip()

    def _require_no_saved_objects(self, db: sqlite3.Connection) -> None:
        def unreadable(error: OSError) -> None:
            raise error

        holds_files = (self.git_dir / "packed-refs").exists() or any(
            files
            for name in ("objects", "refs")
            if (self.git_dir / name).exists()
            for _folder, _subfolders, files in os.walk(self.git_dir / name, onerror=unreadable)
        )
        has_table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'checkpoints'"
        ).fetchone()
        if holds_files or (has_table and db.execute("SELECT 1 FROM checkpoints").fetchone()):
            raise ChangeLedgerError(
                "Checkpoint storage could not be read. The restore points in it were left as they are."
            )

    def _remove_abandoned_scratch(self) -> None:
        """Remove what engines that were ended during a checkpoint left behind.

        A process in another container is not visible here, so a folder also has to be old. Packs
        that Git had not finished don't name their process: only their age tells.
        """
        import psutil

        for unfinished in (self.git_dir / "objects" / "pack").glob("tmp_*"):
            with suppress(OSError):
                if time.time() - unfinished.stat().st_mtime > _ABANDONED_SCRATCH_SECONDS:
                    _discard(unfinished)

        for folder in self.index_dir.glob("*-*"):
            owner = folder.name.partition("-")[0]
            try:
                abandoned = (
                    owner.isdigit()
                    and time.time() - folder.stat().st_mtime > _ABANDONED_SCRATCH_SECONDS
                    and not psutil.pid_exists(int(owner))
                )
            except OSError:
                continue
            if abandoned:
                shutil.rmtree(folder, ignore_errors=True)

    def _forget_converted_indexes(self, db: sqlite3.Connection) -> None:
        """Make files saved under the project's conversion rules be read again, once.

        An index remembers a file as unchanged by its size and time. One written before exact
        bytes were kept would vouch for a converted copy, and an undo would write that copy.
        """

        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT value FROM ledger_schema WHERE key = 'exact_bytes_version'"
        ).fetchone()
        if row is None or str(row["value"]) != _EXACT_BYTES_VERSION:
            for index in self.index_dir.glob("*.index"):
                index.unlink(missing_ok=True)
            db.execute(
                "INSERT INTO ledger_schema(key, value) VALUES ('exact_bytes_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (_EXACT_BYTES_VERSION,),
            )
        db.commit()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        try:
            with closing(sqlite3.connect(self.database_path, timeout=_BUSY_TIMEOUT_SECONDS)) as db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA journal_mode = WAL")
                db.execute("PRAGMA synchronous = FULL")
                db.execute("PRAGMA foreign_keys = ON")
                yield db
        except sqlite3.Error as error:
            if getattr(error, "sqlite_errorcode", 0) & 0xFF == sqlite3.SQLITE_BUSY:
                # Another window saves this project's state right now.
                raise ChangeLedgerBusyError(_BUSY_MESSAGE) from None
            raise ChangeLedgerError("Checkpoint storage is unavailable.") from error

    def _backfill_non_revertible_metadata_locked(
        self,
        db: sqlite3.Connection,
        *,
        migration_required: bool,
    ) -> None:
        """Migrate omission safety without pretending old snapshots are complete.

        Version-one baselines did not catalog every ignored or sensitive path.
        Their exact omission set cannot be reconstructed after the fact, so the
        only honest migration is to make the lineage globally non-revertible.
        New metadata carries an exact, cumulative protected-path set.
        """

        if not migration_required:
            return

        inherited_by_id: dict[str, set[str]] = {}
        rows = db.execute("SELECT * FROM checkpoints ORDER BY sequence ASC").fetchall()
        for row in rows:
            parent_id = str(row["parent_id"] or "")
            protected = set(inherited_by_id.get(parent_id, set()))
            stored = _metadata_path_set(row["non_revertible_json"])
            protected.update(stored)
            metadata, _message, _created_at = self._commit_metadata(str(row["commit_oid"]))
            version = int(metadata.get("version") or 0)
            if row["parent_id"] is None and version < 2:
                protected.add(_ALL_PATHS_NON_REVERTIBLE)
            else:
                omitted = _metadata_path_set(row["omitted_json"])
                for path in omitted:
                    if (
                        path.endswith("/")
                        or self._tree_identity(str(row["commit_oid"]), path) is None
                    ):
                        protected.add(path)
            normalized = sorted(protected)
            db.execute(
                "UPDATE checkpoints SET non_revertible_json = ? WHERE checkpoint_id = ?",
                (json.dumps(normalized, separators=(",", ":")), row["checkpoint_id"]),
            )
            inherited_by_id[str(row["checkpoint_id"])] = set(normalized)

    def _lineage_owner_locked(self, db: sqlite3.Connection, session_id: str) -> str:
        current = _validate_session_id(session_id)
        seen: set[str] = set()
        while True:
            if current in seen:
                raise ChangeLedgerError("Checkpoint session lineage contains a cycle.")
            seen.add(current)
            row = db.execute(
                "SELECT owner_session_id FROM session_lineages WHERE session_id = ?",
                (current,),
            ).fetchone()
            if row is None:
                return current
            current = _validate_session_id(str(row["owner_session_id"] or ""))

    def _reconcile_storage(self, *, session_id: str | None = None) -> None:
        """Repair durable ref/database and restore-operation crash windows.

        Git refs are published before SQLite metadata is committed, while restore
        intents are journaled before any workspace path is displaced.  Holding a
        SQLite write transaction here serializes recovery with every live ledger
        mutation; after a process crash, the ref and journal contain enough data
        to either finish the operation or roll its partial workspace changes back.
        """

        sessions: set[str] = set()
        if session_id is not None:
            sessions.add(_validate_session_id(session_id))

        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            # Read inside the write transaction: another engine's undo is over by then.
            pending = self._read_pending_operation()
            if pending is not None:
                sessions.add(_validate_session_id(str(pending.get("session_id") or "")))
            sessions.update(
                str(row["session_id"])
                for row in db.execute("SELECT DISTINCT session_id FROM checkpoints").fetchall()
            )
            # Read inside the write transaction: refs move only under it, as SQLite does.
            ref_oids = self._session_ref_oids() if sessions else {}
            for session in sorted(sessions):
                self._reconcile_session_ref_locked(db, session, ref_oids)
            if pending is not None and self._reconcile_pending_restore_locked(db, pending):
                self._finish_restore_locked(db)
            db.commit()

    def _reconcile_session_ref_locked(
        self,
        db: sqlite3.Connection,
        session_id: str,
        ref_oids: dict[str, str],
    ) -> None:
        head = self._head_locked(db, session_id)
        ref = f"{_SESSION_REF_PREFIX}{_session_key(session_id)}"
        ref_oid = ref_oids.get(ref)
        if ref_oid is None and head is not None:
            # A head without its ref is repaired below; read that one ref as before first.
            ref_oid = self._ref_oid(ref)
        if head is None and ref_oid is None:
            return
        if head is not None and ref_oid == head.commit_oid:
            return
        if ref_oid is None:
            assert head is not None
            self._git(["update-ref", ref, head.commit_oid, _ZERO_OID], check=True)
            return
        if head is None:
            commits = self._revision_list(ref_oid)
            self._recover_ref_commits_locked(db, session_id, parent=None, commits=commits)
            return
        if self._is_ancestor(head.commit_oid, ref_oid):
            commits = self._revision_list(f"{head.commit_oid}..{ref_oid}")
            self._recover_ref_commits_locked(db, session_id, parent=head, commits=commits)
            return
        if self._is_ancestor(ref_oid, head.commit_oid):
            self._git(["update-ref", ref, head.commit_oid, ref_oid], check=True)
            return
        raise ChangeLedgerError(
            "Checkpoint metadata and its durable Git ref diverged; refusing unsafe recovery."
        )

    def _recover_ref_commits_locked(
        self,
        db: sqlite3.Connection,
        session_id: str,
        *,
        parent: Checkpoint | None,
        commits: tuple[str, ...],
    ) -> None:
        previous = parent
        previous_oid = parent.commit_oid if parent is not None else None
        for commit_oid in commits:
            commit_parent = self._commit_parent_oid(commit_oid)
            if commit_parent != previous_oid:
                raise ChangeLedgerError(
                    "Checkpoint ref history is not a linear continuation of SQLite metadata."
                )
            metadata, fallback_message, committed_at = self._commit_metadata(commit_oid)
            metadata_session = str(metadata.get("session_id") or session_id)
            if metadata_session != session_id:
                raise ChangeLedgerError("Checkpoint ref metadata belongs to another session.")
            checkpoint_id = str(metadata.get("checkpoint_id") or uuid.uuid4())
            existing = db.execute(
                "SELECT * FROM checkpoints WHERE checkpoint_id = ? OR commit_oid = ?",
                (checkpoint_id, commit_oid),
            ).fetchone()
            if existing is not None:
                recovered = self._checkpoint_from_row(existing)
                if recovered.commit_oid != commit_oid or recovered.session_id != session_id:
                    raise ChangeLedgerError("Checkpoint recovery found conflicting metadata.")
                previous = recovered
                previous_oid = commit_oid
                continue
            raw_kind = str(metadata.get("kind") or ("baseline" if previous is None else "turn"))
            kind = raw_kind if raw_kind in _RECORDED_KINDS else "turn"
            message = _bounded_message(str(metadata.get("message") or fallback_message))
            changes = self._changes_between(previous_oid, commit_oid)
            omitted_value = metadata.get("omitted_paths")
            omitted = sorted(_metadata_path_set(omitted_value or []))
            protected = set(previous.non_revertible_paths if previous is not None else ())
            protected_value = metadata.get("non_revertible_paths")
            if isinstance(protected_value, list):
                protected.update(_metadata_path_set(protected_value))
            if previous is None and int(metadata.get("version") or 0) < 2:
                protected.add(_ALL_PATHS_NON_REVERTIBLE)
            else:
                for path in omitted:
                    if path.endswith("/") or self._tree_identity(commit_oid, path) is None:
                        protected.add(path)
            db.execute(
                "INSERT INTO checkpoints (checkpoint_id, session_id, turn_id, step_id, parent_id, "
                "commit_oid, kind, created_at, message, changes_json, omitted_json, "
                "non_revertible_json, reverts_id, redoes_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    checkpoint_id,
                    session_id,
                    _bounded_label(metadata.get("turn_id")),
                    _bounded_label(metadata.get("step_id")),
                    previous.checkpoint_id if previous is not None else None,
                    commit_oid,
                    kind,
                    str(metadata.get("created_at") or committed_at),
                    message,
                    json.dumps([record.__dict__ for record in changes], separators=(",", ":")),
                    json.dumps(omitted, separators=(",", ":")),
                    json.dumps(sorted(protected), separators=(",", ":")),
                    _bounded_label(metadata.get("reverts_id")),
                    _bounded_label(metadata.get("redoes_id")),
                ),
            )
            previous = self._checkpoint_locked(db, checkpoint_id)
            previous_oid = commit_oid
        if previous is not None:
            db.execute(
                "INSERT INTO session_heads(session_id, checkpoint_id) VALUES (?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET checkpoint_id = excluded.checkpoint_id",
                (session_id, previous.checkpoint_id),
            )

    def _reconcile_pending_restore_locked(
        self,
        db: sqlite3.Connection,
        pending: dict[str, Any],
    ) -> bool:
        session_id = _validate_session_id(str(pending.get("session_id") or ""))
        checkpoint_id = str(pending.get("checkpoint_id") or "")
        finalized = db.execute(
            "SELECT checkpoint_id FROM checkpoints WHERE checkpoint_id = ?",
            (checkpoint_id,),
        ).fetchone()
        if finalized is not None:
            return True

        source = self._checkpoint_locked(db, str(pending.get("source_checkpoint_id") or ""))
        head = self._head_locked(db, session_id)
        if head is None or head.checkpoint_id != source.checkpoint_id:
            raise ChangeLedgerError(
                "A pending checkpoint restore no longer matches the recorded session head."
            )
        source_oid = str(pending.get("source_oid") or "")
        restore_oid = str(pending.get("restore_oid") or "")
        if source.commit_oid != source_oid or not restore_oid:
            raise ChangeLedgerError("Pending checkpoint recovery metadata is invalid.")
        paths = _normalize_scope_paths(self.workspace_root, pending.get("paths") or [])
        protected_checkpoints = [source]
        related_id = str(pending.get("redoes_id") or pending.get("reverts_id") or "").strip()
        if related_id:
            protected_checkpoints.append(self._checkpoint_locked(db, related_id))
        self._require_paths_revertible(paths, *protected_checkpoints)

        states: dict[str, str] = {}
        displaced_entries: dict[str, tuple[Path, ...]] = {}
        for path in paths:
            current = self._worktree_identity(path)
            source_identity = self._tree_identity(source_oid, path)
            restore_identity = self._tree_identity(restore_oid, path)
            displaced = self._matching_displaced_entries(path, source_identity)
            displaced_entries[path] = displaced
            if self._is_unfinished_claim(
                path, current, source=source_identity, restore=restore_identity, displaced=displaced
            ):
                _safe_workspace_path(self.workspace_root, path).unlink(missing_ok=True)
                current = None
            if current is None and source_identity is not None and displaced:
                # The process died after moving the source inode aside but before
                # publishing the requested tree entry. Restore the durable source
                # namespace first; the operation can then be rolled back honestly.
                if not _publish_entry_no_replace(
                    displaced[0], _safe_workspace_path(self.workspace_root, path)
                ):
                    raise ChangeLedgerError(
                        "A workspace path was claimed while checkpoint recovery was restoring it."
                    )
                current = self._worktree_identity(path)
            if current == restore_identity:
                states[path] = "restored"
            elif current == source_identity:
                states[path] = "source"
            else:
                states[path] = "external"

        if all(state == "restored" for state in states.values()):
            self._capture_locked(
                db,
                session_id=session_id,
                turn_id=_bounded_label(pending.get("turn_id")),
                step_id=_bounded_label(pending.get("step_id")),
                kind=str(pending.get("kind") or "turn"),
                message=_bounded_message(str(pending.get("message") or "Recovered checkpoint")),
                reverts_id=_bounded_label(pending.get("reverts_id")),
                redoes_id=_bounded_label(pending.get("redoes_id")),
                paths=paths,
                checkpoint_id=checkpoint_id,
            )
            _discard_moved_aside(copy for copies in displaced_entries.values() for copy in copies)
            self._remove_unfinished_copies(paths)
            return True

        rollback_paths = tuple(
            path
            for path, state in states.items()
            if state == "restored"
            and self._tree_identity(source_oid, path) != self._tree_identity(restore_oid, path)
        )
        if rollback_paths:
            self._restore_paths(source_oid, rollback_paths, rollback_oid=restore_oid)
        _discard_moved_aside(copy for copies in displaced_entries.values() for copy in copies)
        self._remove_unfinished_copies(paths)
        # Paths changed by a human or another process are deliberately preserved.
        # The SQLite/ref head remains at ``source`` so a later user-requested
        # revert will surface the ordinary stale-workspace conflict.
        return True

    def _matching_displaced_entries(
        self,
        rel_path: str,
        source_identity: tuple[str, str] | None,
    ) -> tuple[Path, ...]:
        if source_identity is None:
            return ()
        target = _safe_workspace_path(self.workspace_root, rel_path)
        matches: list[Path] = []
        try:
            siblings = tuple(target.parent.iterdir())
        except OSError:
            return ()
        for candidate in siblings:
            if (
                _is_copy_of(target.name, candidate.name, "displaced")
                and self._path_identity(candidate) == source_identity
            ):
                matches.append(candidate)
        return tuple(matches)

    def _unfinished_copies(self, rel_path: str) -> tuple[Path, ...]:
        """What ``_stage_file`` made beside ``rel_path`` for a restore that was cut off."""

        target = _safe_workspace_path(self.workspace_root, rel_path)
        try:
            return tuple(
                path
                for path in target.parent.iterdir()
                if _is_copy_of(target.name, path.name, "staged")
            )
        except OSError:
            return ()

    def _is_unfinished_claim(
        self,
        rel_path: str,
        current: tuple[str, str] | None,
        *,
        source: tuple[str, str] | None,
        restore: tuple[str, str] | None,
        displaced: tuple[Path, ...],
    ) -> bool:
        """Whether a restore was cut off between claiming the name and filling it.

        On a drive without hard links ``_rename_no_replace`` claims a name with an empty file
        before it renames the content into it. The content is then still there under its own name;
        without it the empty file is a person's. A claim may look like an empty file that belongs
        there, but it does not have that file's rights.
        """

        if current is None or current[1] != self._blob_oid(b""):
            return False
        if source is not None and not displaced:
            return False
        if source is not None and current != restore:
            return True
        target = _safe_workspace_path(self.workspace_root, rel_path)
        for copy in self._unfinished_copies(rel_path):
            with suppress(OSError):
                if not os.path.samestat(copy.lstat(), target.lstat()):
                    return True
        return False

    def _remove_unfinished_copies(self, paths: tuple[str, ...]) -> None:
        for path in paths:
            for copy in self._unfinished_copies(path):
                with suppress(OSError):
                    _discard(copy)

    def _pending_restore_payload(
        self,
        *,
        session_id: str,
        action: str,
        source: Checkpoint,
        restore_oid: str,
        paths: tuple[str, ...],
        turn_id: str | None,
        step_id: str | None,
        kind: str,
        message: str,
        reverts_id: str | None = None,
        redoes_id: str | None = None,
    ) -> dict[str, Any]:
        return {
            "version": _PENDING_OPERATION_VERSION,
            "operation_id": str(uuid.uuid4()),
            "checkpoint_id": str(uuid.uuid4()),
            "session_id": session_id,
            "action": action,
            "source_checkpoint_id": source.checkpoint_id,
            "source_oid": source.commit_oid,
            "restore_oid": restore_oid,
            "paths": list(paths),
            "turn_id": turn_id,
            "step_id": step_id,
            "kind": kind,
            "message": message,
            "reverts_id": reverts_id,
            "redoes_id": redoes_id,
        }

    def _write_pending_operation(self, payload: dict[str, Any]) -> None:
        _atomic_write(
            self.pending_operation_path,
            json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            mode=0o600,
        )

    def _read_pending_operation(self) -> dict[str, Any] | None:
        if not self.pending_operation_path.exists():
            return None
        try:
            payload = json.loads(self.pending_operation_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ChangeLedgerError("Pending checkpoint recovery metadata is unreadable.") from exc
        if not isinstance(payload, dict) or payload.get("version") != _PENDING_OPERATION_VERSION:
            raise ChangeLedgerError("Pending checkpoint recovery metadata is invalid.")
        return payload

    def _ref_oid(self, ref: str) -> str | None:
        result = self._git(["rev-parse", "--verify", ref], check=False)
        if result.returncode != 0:
            return None
        return result.stdout.decode("ascii", errors="strict").strip()

    def _session_ref_oids(self) -> dict[str, str]:
        """Every session ref and the commit it names, read with one Git process.

        Reconciling looks at every session the ledger has held, on every ledger
        operation. One ``rev-parse`` per session cost a process start each: on
        Windows 60-100 ms, so 25 sessions in a project made a resumed chat wait
        about 3.5 s, and the wait grew with each new session.
        """
        output = self._git(
            ["for-each-ref", "--format=%(objectname) %(refname)", _SESSION_REF_PREFIX],
            check=True,
        ).stdout
        refs: dict[str, str] = {}
        for line in output.decode("utf-8", errors="replace").splitlines():
            oid, _, name = line.partition(" ")
            if oid and name:
                refs[name] = oid
        return refs

    def _revision_list(self, revision: str) -> tuple[str, ...]:
        output = self._git(["rev-list", "--reverse", revision], check=True).stdout
        return tuple(line for line in output.decode("ascii").splitlines() if line)

    def _is_ancestor(self, older_oid: str, newer_oid: str) -> bool:
        result = self._git(["merge-base", "--is-ancestor", older_oid, newer_oid], check=False)
        if result.returncode not in {0, 1}:
            raise ChangeLedgerError("Checkpoint Git ancestry could not be verified.")
        return result.returncode == 0

    def _commit_parent_oid(self, commit_oid: str) -> str | None:
        output = self._git(["rev-list", "--parents", "-n", "1", commit_oid], check=True).stdout
        parts = output.decode("ascii").strip().split()
        if not parts or parts[0] != commit_oid or len(parts) > 2:
            raise ChangeLedgerError("Checkpoint commit history is invalid.")
        return parts[1] if len(parts) == 2 else None

    def _commit_metadata(self, commit_oid: str) -> tuple[dict[str, Any], str, str]:
        output = self._git(
            ["show", "-s", "--format=%B%x00%cI", commit_oid],
            check=True,
        ).stdout.decode("utf-8", errors="replace")
        message, separator, committed_at = output.rpartition("\x00")
        if not separator:
            raise ChangeLedgerError("Checkpoint commit metadata is invalid.")
        metadata: dict[str, Any] = {}
        display_lines: list[str] = []
        for line in message.rstrip().splitlines():
            if line.startswith(_METADATA_PREFIX):
                encoded = line[len(_METADATA_PREFIX) :].strip()
                try:
                    decoded = base64.urlsafe_b64decode(encoded.encode("ascii"))
                    parsed = json.loads(decoded.decode("utf-8"))
                except (ValueError, UnicodeError, json.JSONDecodeError):
                    raise ChangeLedgerError("Checkpoint commit metadata is invalid.") from None
                if not isinstance(parsed, dict):
                    raise ChangeLedgerError("Checkpoint commit metadata is invalid.")
                metadata = parsed
            else:
                display_lines.append(line)
        return metadata, _bounded_message("\n".join(display_lines).strip()), committed_at.strip()

    def _capture_locked(
        self,
        db: sqlite3.Connection,
        *,
        session_id: str,
        turn_id: str | None,
        step_id: str | None,
        kind: str,
        message: str,
        reverts_id: str | None = None,
        redoes_id: str | None = None,
        paths: tuple[str, ...] | None,
        checkpoint_id: str | None = None,
        turn_start: _TurnStart | None = None,
        require_every_path: bool = True,
        left_out: Iterable[str] = (),
    ) -> Checkpoint:
        head = self._head_locked(db, session_id)
        if head is None:
            turn_start = None
        tree_oid, staged = self._stage_locked(
            session_id,
            turn_start or head,
            paths=paths,
            require_every_path=require_every_path,
            left_out=left_out,
        )
        return self._save_staged_locked(
            db,
            session_id=session_id,
            head=head,
            turn_start=turn_start,
            tree_oid=tree_oid,
            staged=staged,
            turn_id=turn_id,
            step_id=step_id,
            kind=kind,
            message=message,
            reverts_id=reverts_id,
            redoes_id=redoes_id,
            checkpoint_id=checkpoint_id,
        )

    def _stage_locked(
        self,
        session_id: str,
        base: Checkpoint | _TurnStart | None,
        *,
        paths: tuple[str, ...] | None,
        require_every_path: bool,
        left_out: Iterable[str] = (),
    ) -> tuple[str, _StageResult]:
        env = self._session_git_env(session_id)
        base_oid, inherited = _saved_state(base)
        self._read_tree(base_oid, env=env)
        staged = self._stage_workspace(
            env=env,
            paths=paths,
            inherited_non_revertible=inherited,
            require_every_path=require_every_path,
        )
        if left_out:
            omitted = tuple(sorted({*staged.omitted_paths, *left_out}))
            staged = replace(staged, omitted_paths=omitted)
        return self._write_tree(env=env), staged

    def _save_staged_locked(
        self,
        db: sqlite3.Connection,
        *,
        session_id: str,
        head: Checkpoint | None,
        turn_start: _TurnStart | None,
        tree_oid: str,
        staged: _StageResult,
        turn_id: str | None,
        step_id: str | None,
        kind: str,
        message: str,
        reverts_id: str | None = None,
        redoes_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> Checkpoint:
        parent = head
        if turn_start is not None:
            parent = self._record_locked(
                db,
                session_id=session_id,
                turn_id=turn_id,
                step_id=None,
                kind=_TURN_START_KIND,
                message="Workspace before the turn",
                parent=head,
                tree_oid=turn_start.tree_oid,
                staged=turn_start.staged,
            )
        result = self._record_locked(
            db,
            session_id=session_id,
            turn_id=turn_id,
            step_id=step_id,
            kind=kind,
            message=message,
            parent=parent,
            tree_oid=tree_oid,
            staged=staged,
            reverts_id=reverts_id,
            redoes_id=redoes_id,
            checkpoint_id=checkpoint_id,
        )
        # One step for the ref, whatever was recorded underneath: a crash here leaves either the
        # old head or all of it, and recovery reads the commits in between from Git.
        ref = f"{_SESSION_REF_PREFIX}{_session_key(session_id)}"
        self._git(
            ["update-ref", ref, result.commit_oid, head.commit_oid if head else _ZERO_OID],
            check=True,
        )
        db.execute(
            "INSERT INTO session_heads(session_id, checkpoint_id) VALUES (?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET checkpoint_id = excluded.checkpoint_id",
            (session_id, result.checkpoint_id),
        )
        return result

    def _read_tree(self, commit_oid: str | None, *, env: dict[str, str]) -> None:
        # ``--reset`` keeps what the index knows about files that did not change, so listing and
        # adding later need not read the whole project again.
        # A Git that was stopped half-way leaves its lock behind. Nobody else holds it: the caller
        # has the ledger's own write lock.
        with suppress(OSError):
            os.unlink(f"{env['GIT_INDEX_FILE']}.lock")
        if commit_oid is None and not os.path.exists(env["GIT_INDEX_FILE"]):
            return  # It starts empty.
        args = ["--reset", commit_oid] if commit_oid else ["--empty"]
        self._git(["read-tree", *args], env=env, check=True)

    def _write_tree(self, *, env: dict[str, str]) -> str:
        return self._git(["write-tree"], env=env, check=True).stdout.decode("ascii").strip()

    def _record_locked(
        self,
        db: sqlite3.Connection,
        *,
        session_id: str,
        turn_id: str | None,
        step_id: str | None,
        kind: str,
        message: str,
        parent: Checkpoint | None,
        tree_oid: str,
        staged: _StageResult,
        reverts_id: str | None = None,
        redoes_id: str | None = None,
        checkpoint_id: str | None = None,
    ) -> Checkpoint:
        """Write one checkpoint's commit and row. The caller moves the session to it."""

        parent_oid = parent.commit_oid if parent else None
        commit_args = ["commit-tree", tree_oid]
        if parent_oid:
            commit_args.extend(["-p", parent_oid])
        created_at = datetime.now(UTC).isoformat()
        commit_env = build_git_process_env()
        commit_env.update(
            {
                "GIT_AUTHOR_NAME": "Alysis Code Checkpoint",
                "GIT_AUTHOR_EMAIL": "checkpoint@localhost",
                "GIT_COMMITTER_NAME": "Alysis Code Checkpoint",
                "GIT_COMMITTER_EMAIL": "checkpoint@localhost",
                "GIT_AUTHOR_DATE": created_at,
                "GIT_COMMITTER_DATE": created_at,
            }
        )
        safe_message = message or f"{kind} checkpoint"
        resolved_checkpoint_id = checkpoint_id or str(uuid.uuid4())
        commit_metadata = {
            "version": _CHECKPOINT_METADATA_VERSION,
            "checkpoint_id": resolved_checkpoint_id,
            "session_id": session_id,
            "turn_id": turn_id,
            "step_id": step_id,
            "kind": kind,
            "created_at": created_at,
            "message": safe_message,
            "omitted_paths": list(staged.omitted_paths),
            "non_revertible_paths": list(staged.non_revertible_paths),
            "reverts_id": reverts_id,
            "redoes_id": redoes_id,
        }
        encoded_metadata = base64.urlsafe_b64encode(
            json.dumps(commit_metadata, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        commit_message = f"{safe_message}\n\n{_METADATA_PREFIX}{encoded_metadata}"
        commit_oid = (
            self._git(
                commit_args,
                env=commit_env,
                input_bytes=commit_message.encode("utf-8"),
                check=True,
            )
            .stdout.decode()
            .strip()
        )
        changes = self._changes_between(parent_oid, commit_oid)
        db.execute(
            "INSERT INTO checkpoints (checkpoint_id, session_id, turn_id, step_id, parent_id, "
            "commit_oid, kind, created_at, message, changes_json, omitted_json, "
            "non_revertible_json, reverts_id, redoes_id) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                resolved_checkpoint_id,
                session_id,
                turn_id,
                step_id,
                parent.checkpoint_id if parent else None,
                commit_oid,
                kind,
                created_at,
                safe_message,
                json.dumps([record.__dict__ for record in changes], separators=(",", ":")),
                json.dumps(staged.omitted_paths, separators=(",", ":")),
                json.dumps(staged.non_revertible_paths, separators=(",", ":")),
                reverts_id,
                redoes_id,
            ),
        )
        return self._checkpoint_locked(db, resolved_checkpoint_id)

    def _stage_workspace(
        self,
        *,
        env: dict[str, str],
        paths: tuple[str, ...] | None,
        inherited_non_revertible: tuple[str, ...],
        require_every_path: bool = True,
    ) -> _StageResult:
        """Put ``paths`` (or the whole workspace) into the session's index.

        With ``require_every_path`` off, a file that is being written right now, that another
        program keeps to itself, or that no longer fits the limits, is left out and marked as not
        restorable instead of failing the rest: its content at this moment is unknown, so nothing
        may later claim to restore it.
        """

        if paths == ():
            return _StageResult((), tuple(sorted(set(inherited_non_revertible))))
        tracked, candidate_set, ignored_set = self._listed(paths, env=env)
        if paths is not None and _disk_ignores_capitals(self.workspace_root):
            # A tool may have named README.md as "readme.md". Git knows only the first, so the
            # change would be missing from the checkpoint, and from undo.
            found = _with_folders(candidate_set | ignored_set)
            if missing := {path.casefold() for path in paths if path not in found}:
                everything = _with_folders(self._listed(None, env=env)[1])
                spelled = sorted(name for name in everything if name.casefold() in missing)
                for names, more in zip(
                    (tracked, candidate_set, ignored_set),
                    self._listed(spelled, env=env),
                    strict=True,
                ):
                    names |= more
        candidates = sorted(candidate_set)
        protected = set(inherited_non_revertible)
        omitted: set[str] = set(ignored_set)
        # Git says nothing about a named file in a repository inside the project.
        named_folders = {folder for path in paths or () for folder in _folders_above(path)}
        omitted.update(
            f"{folder}/"
            for folder in named_folders
            if os.path.lexists(self.workspace_root / folder / ".git")
        )
        deleted: list[str] = []
        linked_folders: dict[str, bool] = {}
        junctions: dict[str, str | None] = {}
        for path in sorted(tracked):
            if junction := self._junction_above(path, junctions):
                omitted.add(f"{junction}/")
                continue
            # Where a folder became a link, what lies behind the link is not the project's file.
            if os.path.lexists(self.workspace_root / path) and not self._is_behind_link(
                path, linked_folders
            ):
                continue
            if _is_runtime_or_sensitive(path) or _path_is_non_revertible(path, protected):
                omitted.add(path)
            else:
                deleted.append(path)
        expected_identities = {path: None for path in deleted}
        for batch in _batches(deleted):
            self._git(["update-index", "--force-remove", "--", *batch], env=env, check=True)

        accepted: list[str] = []
        folders: dict[str, Path] = {}
        # What the disk said about each file just before it was read, where that settles whether it
        # changed since.
        seen: dict[str, tuple[int, ...]] = {}
        total = 0
        removed = set(deleted)

        def found_to_save(rel_path: str) -> tuple[os.stat_result, int] | None:
            """The file and its size, or None where a checkpoint leaves it out whatever it holds."""
            path = self.workspace_root / rel_path
            if (
                # Git lists a repository inside the project as one folder and never the
                # files in it. A checkpoint could hold no more than the commit it is on,
                # which restores nothing, and cannot hold even that before its first one.
                rel_path.endswith("/")
                or self._junction_above(rel_path, junctions)
                or _is_runtime_or_sensitive(rel_path)
                or _path_is_non_revertible(rel_path, protected)
            ):
                return None
            try:
                found = path.lstat()
                size = (
                    len(os.readlink(path).encode("utf-8"))
                    if stat.S_ISLNK(found.st_mode)
                    else found.st_size
                )
            except OSError:
                return None
            return None if size > self.max_file_bytes else (found, size)

        # Removals are recorded above: they are part of the checkpoint, not left out of it.
        candidates = [path for path in candidates if path not in removed]
        known: dict[str, KnownFile] = {}
        # What goes into the index without Git opening the files for it.
        entries: dict[str, KnownFile] = {}
        held: dict[str, bytes] = {}
        in_one_go = paths is None and not tracked and len(candidates) >= _WORTH_ASKING_ABOUT
        if in_one_go:
            # The first restore point of a chat: what others know of the project need not be read
            # again. Nothing that is left out may be asked about: its content would be stored.
            wanted: dict[str, os.stat_result] = {}
            planned = 0
            for rel_path in candidates:
                # A backslash in a name stands for a folder everywhere here, also when restoring.
                entry = None if "\\" in rel_path else found_to_save(rel_path)
                if entry is not None and planned + entry[1] <= self.max_snapshot_bytes:
                    wanted[rel_path] = entry[0]
                    planned += entry[1]
            known = self._known_unchanged(wanted, env=env)
        for group in _batches(candidates, _READ_AT_ONCE):
            to_read: list[tuple[str, os.stat_result, int]] = []
            planned = total
            for rel_path in group:
                entry = found_to_save(rel_path)
                if entry is None or planned + entry[1] > self.max_snapshot_bytes:
                    junction = self._junction_above(rel_path, junctions)
                    omitted.add(f"{junction}/" if junction else rel_path)
                    continue
                found, size = entry
                planned += size
                file = known.get(rel_path)
                if file is not None and _stat_fingerprint(found) == _stat_fingerprint(
                    wanted[rel_path]
                ):
                    entries[rel_path] = file
                    expected_identities[rel_path] = file.mode, file.oid
                    seen[rel_path] = _stat_fingerprint(found)
                    total += size
                else:
                    to_read.append((rel_path, found, size))
            # Later, a file saved again while the others were read would count as settled.
            before = time.time_ns()
            contents = self._worktree_contents([path for path, _, _ in to_read], folders)
            for (rel_path, found, size), (identity, data, read) in zip(
                to_read, contents, strict=True
            ):
                if identity is None or identity == ("unstable", "unstable"):
                    if not require_every_path:
                        omitted.add(rel_path)
                        continue
                    raise StaleWorkspaceError(
                        "Workspace files changed while the checkpoint was being captured; retry."
                    )
                report_progress()
                total += size
                expected_identities[rel_path] = identity
                if _settled(found, before):
                    seen[rel_path] = _stat_fingerprint(found)
                if in_one_go and data is not None and _settled(read, before):
                    held[rel_path] = data
                    entries[rel_path] = as_known_file(*identity, read)
                else:
                    accepted.append(rel_path)
            if sum(map(len, held.values())) >= _HELD_BYTES:
                accepted.extend(self._not_stored(held, entries))
        accepted.extend(self._not_stored(held, entries))
        if entries and not self._write_checked_index(entries, env=env):
            accepted = sorted([*accepted, *entries])
        incomplete = False
        for batch in _batches(self._add_many(accepted, expected_identities, env=env)):
            added = self._git(["add", "--", *batch], env=env, check=False)
            if added.returncode == 0:
                continue
            if require_every_path:
                incomplete = True  # Where a file went away meanwhile, that is what is said below.
                break
            # One file that went away meanwhile fails the whole batch; only that one is left out.
            failed = [
                path
                for path in batch
                if self._git(["add", "--", path], env=env, check=False).returncode != 0
            ]
            if len(failed) == _BATCH_FILES:
                # It isn't the files: a full disk, say. The next thousands would fail as well.
                raise ChangeLedgerError("Checkpoint Git operation failed.")
            omitted.update(failed)
        linked_folders.clear()
        folders.clear()
        stale = [
            path
            for path, expected in expected_identities.items()
            if (path not in removed or not self._is_behind_link(path, linked_folders))
            and not self._is_as_seen(path, seen.get(path))
            and self._worktree_identity(path, folders) != expected
        ]
        if stale and require_every_path:
            raise StaleWorkspaceError(
                "Workspace files changed while the checkpoint was being captured; retry."
            )
        if incomplete:
            raise ChangeLedgerError("Checkpoint Git operation failed.")
        omitted.update(stale)
        # The index was the base's tree when it was listed.
        in_base = _with_folders(tracked) if require_every_path else set()
        protected.update(path for path in omitted if path not in in_base)
        if len(omitted) > _MAX_OMITTED_PATHS or len(protected) > _MAX_OMITTED_PATHS:
            raise _TooMuchLeftOut(
                "Checkpoint omission metadata exceeds the safe limit; refusing an incomplete snapshot."
            )
        return _StageResult(tuple(sorted(omitted)), tuple(sorted(protected)))

    def _add_many(
        self,
        paths: list[str],
        identities: dict[str, tuple[str, str] | None],
        *,
        env: dict[str, str],
    ) -> list[str]:
        """Save a large project's files with few Git processes. Returns those still to be saved."""

        if len(paths) <= _BATCH_FILES:
            return paths
        left: list[str] = []
        files: list[str] = []
        for path in paths:
            # A folder where Git knows a file: ``git add`` follows that, this command doesn't.
            (left if identities[path] == _FOLDER else files).append(path)
        for batch in _batches(files, _BULK_FILES):
            added = self._git(
                [
                    # Git for Windows makes sure that each file is on the disk before the next one.
                    # Once at the end is as safe.
                    *(["-c", "core.fsyncMethod=batch"] if os.name == "nt" else []),
                    *("update-index", "--add", "--replace", "-z", "--stdin"),
                ],
                env=env,
                input_bytes=b"".join(os.fsencode(path) + b"\0" for path in batch),
                check=False,
            )
            # One file that can't be saved fails the group. A name Git takes for unsafe is only
            # reported.
            if added.returncode != 0 or added.stderr:
                left.extend(batch)
        return left

    def _is_as_seen(self, rel_path: str, seen: tuple[int, ...] | None) -> bool:
        if seen is None:
            return False
        try:
            return _stat_fingerprint(os.lstat(self.workspace_root / rel_path)) == seen
        except OSError:
            return False

    def _listed(
        self, paths: Iterable[str] | None, *, env: dict[str, str]
    ) -> tuple[set[str], set[str], set[str]]:
        """What Git lists at ``paths`` (or in the whole workspace): saved, saved or new, ignored."""

        tracked: set[str] = set()
        candidates: set[str] = set()
        ignored: set[str] = set()
        for scope in [None] if paths is None else _batches(list(paths)):
            pathspec = [] if scope is None else ["--", *scope]
            # "-t" puts a letter and a space before each path; "?" says it isn't saved.
            listing = ["ls-files", "-t", "-co", "--exclude-standard", "-z", *pathspec]
            for part in self._git(listing, env=env, check=True).stdout.split(b"\0"):
                if part:
                    path = _decode_git_path(part[2:])
                    candidates.add(path)
                    if not part.startswith(b"?"):
                        tracked.add(path)
            listing = ["ls-files", "-o", "-i", "--exclude-standard", "--directory", "-z", *pathspec]
            raw = self._git(listing, env=env, check=True).stdout
            ignored.update(_decode_git_path(part) for part in raw.split(b"\0") if part)
        return tracked, candidates, ignored

    def _changes_between(self, parent_oid: str | None, commit_oid: str) -> tuple[ChangeRecord, ...]:
        if parent_oid:
            args = [
                "diff-tree",
                "--no-commit-id",
                "--name-status",
                "-r",
                "-z",
                parent_oid,
                commit_oid,
            ]
        else:
            args = [
                "diff-tree",
                "--root",
                "--no-commit-id",
                "--name-status",
                "-r",
                "-z",
                commit_oid,
            ]
        parts = [part for part in self._git(args, check=True).stdout.split(b"\0") if part]
        records: list[ChangeRecord] = []
        index = 0
        while index < len(parts):
            status_text = parts[index].decode("ascii", errors="replace")
            index += 1
            status_code = status_text[:1]
            if status_code in {"R", "C"} and index + 1 < len(parts):
                old_path = _decode_git_path(parts[index])
                new_path = _decode_git_path(parts[index + 1])
                index += 2
                records.append(
                    ChangeRecord(status=status_code, path=new_path, previous_path=old_path)
                )
            elif index < len(parts):
                records.append(
                    ChangeRecord(status=status_code, path=_decode_git_path(parts[index]))
                )
                index += 1
        return tuple(records)

    @staticmethod
    def _require_paths_revertible(paths: tuple[str, ...], *checkpoints: Checkpoint) -> None:
        protected = {path for checkpoint in checkpoints for path in checkpoint.non_revertible_paths}
        unsafe = [path for path in paths if _path_is_non_revertible(path, protected)]
        if unsafe:
            raise ChangeLedgerError(
                "Checkpoint contains paths whose earlier bytes were not captured; "
                "refusing a non-revertible restore."
            )

    def _require_paths_match(
        self, commit_oid: str, paths: tuple[str, ...], *, restore_oid: str
    ) -> None:
        junctions: dict[str, str | None] = {}
        stale = [
            path
            for path in paths
            if self._worktree_identity(path) != self._tree_identity(commit_oid, path)
            # Checkpoints from before junctions were left out list the files behind one as new files.
            # Taking those back would delete files that are the project's in another place.
            or (
                self._junction_above(path, junctions)
                and self._tree_identity(restore_oid, path) is None
            )
        ]
        if stale:
            raise StaleWorkspaceError(
                "Workspace files changed after the checkpoint; refusing to overwrite newer work."
            )

    def _restore_paths(self, commit_oid: str, paths: tuple[str, ...], *, rollback_oid: str) -> None:
        restored: list[_RestoreMutation] = []
        try:
            for rel_path in paths:
                restored.append(
                    self._restore_one(
                        commit_oid,
                        rel_path,
                        expected_identity=self._tree_identity(rollback_oid, rel_path),
                    )
                )
        except Exception as exc:
            rollback_failed = False
            for mutation in reversed(restored):
                try:
                    self._rollback_restore(mutation)
                except Exception:
                    rollback_failed = True
            if rollback_failed:
                raise ChangeLedgerError(
                    "A concurrent edit interrupted checkpoint restore and automatic rollback; "
                    "newer workspace content was preserved."
                ) from exc
            if isinstance(exc, ChangeLedgerError):
                raise
            raise ChangeLedgerError("Unable to restore the checkpoint safely.") from None
        self._finalize_restore(*restored)

    @staticmethod
    def _finalize_restore(*restored: _RestoreMutation) -> None:
        # Every file is restored by now, so a copy that can't go must not fail the undo.
        _discard_moved_aside(
            mutation.displaced_path for mutation in restored if mutation.displaced_path is not None
        )

    def _restore_one(
        self,
        commit_oid: str,
        rel_path: str,
        *,
        expected_identity: tuple[str, str] | None = None,
    ) -> _RestoreMutation:
        target = _safe_workspace_path(self.workspace_root, rel_path)
        identity = self._tree_identity(commit_oid, rel_path)
        blob: bytes | None = None
        if identity is not None:
            mode, _oid = identity
            if mode == "160000":
                raise ChangeLedgerError("Submodule entries are not modified by checkpoints.")
            blob = self._git(["show", f"{commit_oid}:{rel_path}"], check=True).stdout

        displaced = self._displace_matching(
            target,
            rel_path=rel_path,
            expected_identity=expected_identity,
        )
        try:
            self._install_tree_entry_no_replace(
                target, identity=identity, blob=blob, replaced=displaced
            )
        except FileExistsError as exc:
            # A writer claimed the name after the verified version was moved
            # aside. Their content wins. The old agent version remains durable
            # in ``rollback_oid``, so the private duplicate can be removed.
            if displaced is not None:
                _discard(displaced)
            raise StaleWorkspaceError(
                "Workspace files changed after the checkpoint; refusing to overwrite newer work."
            ) from exc
        except Exception:
            if displaced is not None and not _publish_entry_no_replace(displaced, target):
                raise ChangeLedgerError(
                    f"Unable to restore {rel_path}; a recovery copy remains at {displaced.name}."
                ) from None
            raise

        if identity is None:
            _remove_empty_parents(target.parent, stop=self.workspace_root)
        return _RestoreMutation(
            rel_path=rel_path,
            before_identity=expected_identity,
            after_identity=identity,
            displaced_path=displaced,
        )

    def _displace_matching(
        self,
        target: Path,
        *,
        rel_path: str,
        expected_identity: tuple[str, str] | None,
    ) -> Path | None:
        if self._path_identity(target) != expected_identity:
            raise StaleWorkspaceError(
                "Workspace files changed after the checkpoint; refusing to overwrite newer work."
            )
        if expected_identity is None:
            return None

        displaced = _free_name(target, "displaced")
        target_was_displaced = False
        try:
            try:
                os.replace(target, displaced)
                target_was_displaced = True
            except OSError as exc:
                raise StaleWorkspaceError(
                    "Workspace files changed after the checkpoint; refusing to overwrite newer work."
                ) from exc
            if self._path_identity(displaced) != expected_identity:
                if not _publish_entry_no_replace(displaced, target):
                    raise ChangeLedgerError(
                        f"A concurrent edit to {rel_path} was preserved at {displaced.name}."
                    )
                raise StaleWorkspaceError(
                    "Workspace files changed after the checkpoint; refusing to overwrite newer work."
                )
            return displaced
        finally:
            if not target_was_displaced:
                displaced.unlink(missing_ok=True)

    def _install_tree_entry_no_replace(
        self,
        target: Path,
        *,
        identity: tuple[str, str] | None,
        blob: bytes | None,
        replaced: Path | None,
    ) -> None:
        if identity is None:
            if os.path.lexists(target):
                raise FileExistsError(os.fspath(target))
            return
        mode, _oid = identity
        target.parent.mkdir(parents=True, exist_ok=True)
        if mode == "120000":
            assert blob is not None
            os.symlink(blob.decode("utf-8"), target)
            return
        if mode not in {"100644", "100755"}:
            raise ChangeLedgerError("Unsupported checkpoint entry type.")
        assert blob is not None
        executable = mode == "100755"
        permissions = _restored_permissions(executable=executable, replaced=replaced)
        staged = _stage_file(target, blob, mode=permissions, executable=executable)
        try:
            if not _publish_entry_no_replace(staged, target):
                raise FileExistsError(os.fspath(target))
        finally:
            staged.unlink(missing_ok=True)

    def _rollback_restore(self, mutation: _RestoreMutation) -> None:
        target = _safe_workspace_path(self.workspace_root, mutation.rel_path)
        discard = self._displace_matching(
            target,
            rel_path=mutation.rel_path,
            expected_identity=mutation.after_identity,
        )
        try:
            if mutation.displaced_path is not None:
                target.parent.mkdir(parents=True, exist_ok=True)
                if not _publish_entry_no_replace(mutation.displaced_path, target):
                    raise ChangeLedgerError(
                        f"Unable to roll back {mutation.rel_path}; newer content was preserved."
                    )
            elif os.path.lexists(target):
                raise StaleWorkspaceError(
                    "Workspace files changed during rollback; refusing to overwrite newer work."
                )
        finally:
            if discard is not None:
                _discard(discard)

    def _tree_identity(self, commit_oid: str, rel_path: str) -> tuple[str, str] | None:
        raw = self._git(["ls-tree", "-z", commit_oid, "--", rel_path], check=True).stdout
        if not raw:
            return None
        header, _separator, _path = raw.partition(b"\t")
        mode, _kind, oid = header.decode("ascii").split(" ", 2)
        return mode, oid

    def _is_behind_link(self, rel_path: str, known: dict[str, bool]) -> bool:
        """Whether a folder above ``rel_path`` is a link. ``known`` keeps the folders looked at."""

        folder = rel_path.rpartition("/")[0]
        if not folder:
            return False
        if folder not in known:
            known[folder] = (self.workspace_root / folder).is_symlink() or self._is_behind_link(
                folder, known
            )
        return known[folder]

    def _junction_above(self, rel_path: str, known: dict[str, str | None]) -> str | None:
        """The folder above ``rel_path`` that is a Windows junction.

        Git walks through a junction as if it were a folder, so it lists what lies behind one. Where
        it leads out of the project, those files aren't the project's. Where it stays inside, each
        is a second name for a file the project has in another place: taking back a junction that a
        turn made would delete the file itself. Both are left out whole. ``known`` keeps the folders
        looked at.
        """

        folder = rel_path.rpartition("/")[0]
        if not folder:
            return None
        if folder not in known:
            known[folder] = self._junction_above(folder, known) or (
                folder if (self.workspace_root / folder).is_junction() else None
            )
        return known[folder]

    def _worktree_identity(
        self, rel_path: str, folders: dict[str, Path] | None = None
    ) -> tuple[str, str] | None:
        """``folders`` keeps where the folders looked at really are, for many files at once."""

        folder, _, name = rel_path.replace("\\", "/").strip("/").rpartition("/")
        if folders is None or not name:
            return self._path_identity(_safe_workspace_path(self.workspace_root, rel_path))
        if folder not in folders:
            folders[folder] = _safe_workspace_path(self.workspace_root, f"{folder}/_").parent
        return self._path_identity(folders[folder] / name)

    def _worktree_contents(
        self, rel_paths: list[str], folders: dict[str, Path]
    ) -> list[tuple[tuple[str, str] | None, bytes | None, os.stat_result | None]]:
        """``_path_content`` of many files, several at a time."""

        places: list[Path] = []
        for path in rel_paths:
            folder, _, name = path.replace("\\", "/").strip("/").rpartition("/")
            if folder not in folders:
                folders[folder] = _safe_workspace_path(self.workspace_root, f"{folder}/_").parent
            places.append(folders[folder] / name)
        if len(places) < 2:
            return [self._path_content(place) for place in places]
        with ThreadPoolExecutor(_READERS, thread_name_prefix="alysis-ledger-read") as readers:
            return list(readers.map(self._path_content, places))

    def _store(self, contents: Iterable[bytes]) -> None:
        """Save many contents at once. As files of their own, each would be scanned for viruses."""

        stream = b"".join(b"blob\ndata %d\n%b\n" % (len(content), content) for content in contents)
        settings = ["-c", "pack.compression=1"]
        if len(stream) >= _HELD_FILE_BYTES:
            # Git would write fewer than a hundred contents a second time, as files of their own.
            settings += ["-c", "fastimport.unpackLimit=0"]
        self._git(
            [*settings, "fast-import", "--quiet", "--depth=0"],
            input_bytes=stream,
            check=True,
        )

    def _not_stored(self, held: dict[str, bytes], entries: dict[str, KnownFile]) -> list[str]:
        """Save what is ``held``. Returns the files that Git has to read itself instead."""

        left: list[str] = []
        try:
            if held:
                self._store(held.values())
        except ChangeLedgerBusyError:
            raise
        except ChangeLedgerError:
            left = list(held)
            for path in left:
                del entries[path]
        held.clear()
        return left

    def _write_checked_index(self, files: dict[str, KnownFile], *, env: dict[str, str]) -> bool:
        """Make ``files`` the index, if Git accepts each of their names."""

        lines = b"".join(
            b"%b %b\t%b\0" % (file.mode.encode(), file.oid.encode(), os.fsencode(path))
            for path, file in files.items()
        )
        index = Path(env["GIT_INDEX_FILE"])
        # Each index gets a name of its own: on Windows, a virus scanner can still hold the last one,
        # which then can be neither removed nor written again.
        checked = self._git(
            ["update-index", "-z", "--index-info"],
            env={**env, "GIT_INDEX_FILE": os.fspath(index.with_name("checked"))},
            input_bytes=lines,
            check=False,
        )
        if checked.returncode != 0 or checked.stderr:
            return False
        try:
            # Git's own entries say nothing about the disk, so its next look would read each file.
            write_index(index, files, self._object_hash_name)
        except OSError as exc:
            _logger.info("Git reads every file itself, because its list can't be written: %s", exc)
            with suppress(OSError):
                index.unlink(missing_ok=True)
            return False
        return True

    def _known_unchanged(
        self, files: dict[str, os.stat_result], *, env: dict[str, str]
    ) -> dict[str, KnownFile]:
        """Those of ``files`` whose content is known without reading them.

        Contents may be stored here, so ``files`` are only those that the checkpoint takes. Git
        itself has the last word, by the same look that finds the changed files at each later
        message of the chat. Any doubt or failure only means that a file is read.
        """
        now = time.time_ns()
        on_disk = {path: found for path, found in files.items() if _settled(found, now)}
        index = Path(env["GIT_INDEX_FILE"])
        known: dict[str, KnownFile] = {}
        for ask in (self._known_to_other_chats, self._known_to_the_repository):
            wanted = {path: found for path, found in on_disk.items() if path not in known}
            if len(wanted) < _WORTH_ASKING_ABOUT:
                break
            try:
                known.update(ask(wanted, index.with_name("copy")))
            except CommandCancelledError:
                raise
            except (OSError, ValueError, subprocess.SubprocessError, ChangeLedgerError) as exc:
                _logger.info("Every file is read, because Git can't tell: %s", exc)
        if not known:
            return {}
        if os.name == "nt":
            known = {path: file._replace(mode="100644") for path, file in known.items()}
        # A setting of the person's Git can make it compare size and time only.
        every_detail = ["-c", "core.checkStat=default", "-c", "core.trustctime=true"]
        compared = index.with_name("known")
        try:
            write_index(compared, known, self._object_hash_name)
            # Lists what the disk describes in another way. It reads none of the files.
            changed = self._git(
                [*every_detail, "diff-files", "--name-only", "-z"],
                env={**env, "GIT_INDEX_FILE": os.fspath(compared)},
                check=True,
            ).stdout
            for path in changed.split(b"\0"):
                known.pop(_decode_git_path(path), None)
        except (OSError, ChangeLedgerError) as exc:
            _logger.info("Every file is read, because Git can't compare them: %s", exc)
            return {}
        return known

    def _known_to_other_chats(
        self, on_disk: dict[str, os.stat_result], copy: Path
    ) -> dict[str, KnownFile]:
        """What the restore points of the chat that saved last in this project know."""

        indexes = sorted(self.index_dir.glob("*.index"), key=lambda path: path.stat().st_mtime_ns)
        if not indexes:
            return {}

        def run(args: list[str], env: dict[str, str]) -> bytes:
            return self._git(args, env={**build_git_process_env(), **env}, check=True).stdout

        listed = read_index(indexes[-1], copy, run)
        files = {
            path: file
            for path, file in listed.items()
            if path in on_disk and file.is_as_on_disk(on_disk[path])
        }
        # Without its content in the store, a file can't be brought back.
        stored = self._stored(sorted({file.oid for file in files.values()}))
        return {path: file for path, file in files.items() if file.oid in stored}

    def _known_to_the_repository(
        self, on_disk: dict[str, os.stat_result], copy: Path
    ) -> dict[str, KnownFile]:
        """What the project's own repository knows. The contents are saved here."""

        repository = ProjectRepository(self.workspace_root, limit=self.git_limit)
        files = {
            path: file
            for path, file in repository.files(copy).items()
            if path in on_disk and file.is_as_on_disk(on_disk[path])
        }
        same, changed = repository.kept_as_on_disk(files)
        taken = self._take_packed(repository, {files[path].oid for path in same})
        known = {path: files[path] for path in same if files[path].oid in taken}
        changed += [path for path in same if path not in known]

        def store(paths: list[str]) -> dict[str, KnownFile]:
            group = repository.exact_contents(paths, files)
            if group:
                self._store(content for _path, content in group)
            return {path: files[path]._replace(oid=self._blob_oid(data)) for path, data in group}

        # Each thread reports progress and can be stopped like this one.
        with ThreadPoolExecutor(_STORING, thread_name_prefix="alysis-ledger-store") as pool:
            groups = [
                pool.submit(copy_context().run, store, paths)
                for paths in in_batches(changed, files)
            ]
            try:
                for group in groups:
                    known.update(group.result())
            except BaseException:
                for group in groups:
                    group.cancel()
                raise
        return known

    def _take_packed(self, repository: ProjectRepository, names: set[str]) -> set[str]:
        """Copy contents of the project's repository as they are. Returns those that are now here.

        Git names each content anew while it takes the pack in, so a damaged one isn't among them.
        """
        names = {name for name in names if len(name) == len(self._blob_oid(b""))}
        # A pack is kept whole, also what the store has already.
        here = self._stored(names) if names else set()
        names -= here
        if not names:
            return here
        try:
            # As large as the project. The system removes it, also when the engine is ended.
            with tempfile.TemporaryFile(dir=self.index_dir) as pack:
                repository.pack(sorted(names), pack)
                pack.seek(0)
                self._git(["index-pack", "--stdin"], stdin=pack, check=True)
            return here | self._stored(names)
        except (ChangeLedgerBusyError, CommandCancelledError, subprocess.TimeoutExpired):
            raise
        except (OSError, ValueError, subprocess.SubprocessError, ChangeLedgerError) as exc:
            _logger.info("Contents are copied one by one, because Git can't pack them: %s", exc)
            return here

    def _stored(self, names: Iterable[str]) -> set[str]:
        """Those of ``names`` that are contents in the store."""
        asked = "".join(f"{name}\n" for name in names).encode("ascii")
        answer = self._git(["cat-file", "--batch-check"], input_bytes=asked, check=True).stdout
        return {
            line.split(b" ")[0].decode("ascii")
            for line in answer.splitlines()
            if line.split(b" ")[1:2] == [b"blob"]
        }

    def _state_now(self, rel_path: str) -> tuple[str, str] | None:
        """What tells whether someone changed a file since: its identity. A file too large for a
        checkpoint goes by its size and time. No undo touches it, and reading gigabytes would
        hold up every step."""

        path = _safe_workspace_path(self.workspace_root, rel_path)
        try:
            found = path.lstat()
        except OSError:
            return self._path_identity(path)
        if stat.S_ISREG(found.st_mode) and found.st_size > self.max_file_bytes:
            return "100644", f"{found.st_size}-{found.st_mtime_ns}"
        return self._path_identity(path)

    def _blob_digest(self, size: int):
        # Equivalent to `git hash-object --stdin` (no path or filters). Baseline
        # capture checks every file twice; spawning Git for each hash adds
        # thousands of process launches in a normal repository, especially costly
        # on Windows. Keep the existing before/after stat and content checks.
        digest = hashlib.new(self._object_hash_name, usedforsecurity=False)
        digest.update(f"blob {size}\0".encode("ascii"))
        return digest

    def _blob_oid(self, data: bytes) -> str:
        digest = self._blob_digest(len(data))
        digest.update(data)
        return digest.hexdigest()

    def _path_identity(self, path: Path) -> tuple[str, str] | None:
        return self._path_content(path)[0]

    def _path_content(
        self, path: Path
    ) -> tuple[tuple[str, str] | None, bytes | None, os.stat_result | None]:
        """What is at ``path``; for a file up to ``_HELD_FILE_BYTES`` also its bytes
        and what the disk says about them.

        Many files are read at once, so the bytes of a larger one are let go here."""

        unstable = ("unstable", "unstable"), None, None
        if not os.path.lexists(path):
            return None, None, None
        if path.is_symlink():
            before = path.lstat()
            data = os.readlink(path).encode("utf-8")
            after = path.lstat()
            if _stat_fingerprint(before) != _stat_fingerprint(after):
                return unstable
            return ("120000", self._blob_oid(data)), None, None
        if not path.is_file():
            return _FOLDER, None, None
        try:
            with path.open("rb") as stream:
                before = os.fstat(stream.fileno())
                digest, read = self._blob_digest(before.st_size), 0
                held: list[bytes] = []
                while chunk := stream.read(_READ_BYTES):
                    digest.update(chunk)
                    read += len(chunk)
                    if read <= _HELD_FILE_BYTES:
                        held.append(chunk)
                after = os.fstat(stream.fileno())
        except (FileNotFoundError, IsADirectoryError, PermissionError):
            return unstable
        if _stat_fingerprint(before) != _stat_fingerprint(after) or read != before.st_size:
            return unstable
        executable = bool(after.st_mode & stat.S_IXUSR) and os.name != "nt"
        identity = "100755" if executable else "100644", digest.hexdigest()
        if read > _HELD_FILE_BYTES:
            return identity, None, None
        return identity, b"".join(held), after

    def _session_git_env(self, session_id: str) -> dict[str, str]:
        env = build_git_process_env()
        env["GIT_INDEX_FILE"] = os.fspath(self.index_dir / f"{_session_key(session_id)}.index")
        return env

    @contextmanager
    def _private_index(self) -> Iterator[dict[str, str]]:
        """The environment for an index that no other Git process uses.

        Git locks an index with a file next to it. A Git process that is ended leaves that
        file, or goes on writing after its engine has ended. With an index of its own, no
        checkpoint can be stopped or changed by what an earlier one left.
        """
        folder = Path(tempfile.mkdtemp(prefix=f"{os.getpid()}-", dir=self.index_dir))
        try:
            env = build_git_process_env()
            env["GIT_INDEX_FILE"] = os.fspath(folder / "index")
            yield env
        finally:
            shutil.rmtree(folder, ignore_errors=True)

    def _git(
        self,
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        input_bytes: bytes | None = None,
        stdin: IO[bytes] | None = None,
        check: bool,
        limit: PatientLimit | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        result = self._run_git(args, env=env, input_bytes=input_bytes, stdin=stdin, limit=limit)
        report_progress()
        if check and result.returncode != 0:
            raise ChangeLedgerError("Checkpoint Git operation failed.")
        return result

    def _run_git(
        self,
        args: list[str],
        *,
        env: dict[str, str] | None = None,
        input_bytes: bytes | None = None,
        stdin: IO[bytes] | None = None,
        limit: PatientLimit | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        process_env = dict(env or build_git_process_env())
        # A file's name is never a pattern, also when it holds brackets or a star. For check-ignore
        # it is none anyway, and it gives no answer at all with this set.
        if args[0] != "check-ignore":
            process_env["GIT_LITERAL_PATHSPECS"] = "1"
        command = [
            # Index and reference updates run hooks. A relative core.hooksPath in the
            # user's own configuration finds them in the work tree: the project.
            *build_git_cmd(self.storage_dir, [], env=process_env),
            *(["-c", "core.longpaths=true"] if os.name == "nt" else []),
            "--git-dir=objects.git",
            # Git refuses to make a bare repository that is given a work tree.
            *([] if args[0] == "init" else [f"--work-tree={os.fspath(self.workspace_root)}"]),
            "-c",
            "core.autocrlf=false",
            "-c",
            "core.filemode=false" if os.name == "nt" else "core.filemode=true",
            *args,
        ]
        try:
            return run_patiently(
                command,
                limit=limit or self.git_limit,
                input=input_bytes,
                **({} if stdin is None else {"stdin": stdin}),
                cwd=self.storage_dir,
                env=process_env,
            )
        except subprocess.TimeoutExpired:
            raise ChangeLedgerBusyError(
                "Saving a restore point took too long. This computer may be busy."
            ) from None
        except OSError:
            raise ChangeLedgerError(
                "Checkpoint storage could not start Git. Install Git and check that it can run."
            ) from None

    def _head_locked(self, db: sqlite3.Connection, session_id: str) -> Checkpoint | None:
        row = db.execute(
            "SELECT c.* FROM session_heads h JOIN checkpoints c "
            "ON c.checkpoint_id = h.checkpoint_id WHERE h.session_id = ?",
            (session_id,),
        ).fetchone()
        return self._checkpoint_from_row(row) if row is not None else None

    def _checkpoint_locked(self, db: sqlite3.Connection, checkpoint_id: str) -> Checkpoint:
        clean = str(checkpoint_id or "").strip()
        row = db.execute("SELECT * FROM checkpoints WHERE checkpoint_id = ?", (clean,)).fetchone()
        if row is None:
            raise ChangeLedgerError("Checkpoint was not found.")
        return self._checkpoint_from_row(row)

    @staticmethod
    def _checkpoint_from_row(row: sqlite3.Row) -> Checkpoint:
        changes = tuple(ChangeRecord(**item) for item in json.loads(row["changes_json"]))
        return Checkpoint(
            checkpoint_id=row["checkpoint_id"],
            session_id=row["session_id"],
            turn_id=row["turn_id"],
            step_id=row["step_id"],
            parent_id=row["parent_id"],
            commit_oid=row["commit_oid"],
            kind=row["kind"],
            created_at=row["created_at"],
            message=row["message"],
            changes=changes,
            omitted_paths=tuple(json.loads(row["omitted_json"])),
            non_revertible_paths=tuple(json.loads(row["non_revertible_json"])),
            reverts_id=row["reverts_id"],
            redoes_id=row["redoes_id"],
        )


def _validate_session_id(value: str) -> str:
    clean = str(value or "").strip()
    if not _SESSION_RE.fullmatch(clean):
        raise ChangeLedgerError("Invalid checkpoint session identifier.")
    return clean


def _bounded_label(value: str | None) -> str | None:
    clean = str(value or "").strip()
    return clean[:256] or None


def _bounded_message(value: str) -> str:
    return str(value or "").replace("\x00", "")[:1000]


def _session_key(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]


def _decode_git_path(raw: bytes) -> str:
    return raw.decode("utf-8", errors="surrogateescape").replace("\\", "/")


def _metadata_path_set(raw: object) -> set[str]:
    try:
        values = json.loads(str(raw)) if isinstance(raw, str) else raw
    except json.JSONDecodeError as exc:
        raise ChangeLedgerError("Checkpoint omission metadata is invalid.") from exc
    if not isinstance(values, (list, tuple)):
        raise ChangeLedgerError("Checkpoint omission metadata is invalid.")
    result: set[str] = set()
    for value in values:
        if not isinstance(value, str):
            raise ChangeLedgerError("Checkpoint omission metadata is invalid.")
        if value == _ALL_PATHS_NON_REVERTIBLE:
            result.add(value)
            continue
        trailing_slash = value.replace("\\", "/").endswith("/")
        normalized = value.replace("\\", "/").strip("/")
        if (
            not normalized
            or normalized.startswith("../")
            or "/../" in f"/{normalized}/"
            or "\x00" in normalized
        ):
            raise ChangeLedgerError("Checkpoint omission metadata is invalid.")
        result.add(f"{normalized}/" if trailing_slash else normalized)
    return result


def _path_is_non_revertible(rel_path: str, protected: set[str]) -> bool:
    normalized = rel_path.replace("\\", "/").strip("/")
    if _ALL_PATHS_NON_REVERTIBLE in protected or normalized in protected:
        return True
    return any(
        item.endswith("/") and normalized.startswith(item)
        for item in protected
        if item != _ALL_PATHS_NON_REVERTIBLE
    )


def _is_runtime_or_sensitive(rel_path: str) -> bool:
    parts = tuple(part.lower() for part in Path(rel_path).parts)
    if not parts or parts[0] in {".git", ".alysis"}:
        return True
    # Keep the checkpoint boundary aligned with the filesystem tools' canonical
    # credential policy.  A narrower second list here previously allowed files
    # such as .npmrc, .netrc, cloud credentials, secret YAML, and keystores to
    # be copied into the external Git object database.
    return classify_sensitive_path(rel_path).sensitive


def _safe_workspace_path(root: Path, rel_path: str) -> Path:
    normalized = rel_path.replace("\\", "/").lstrip("/")
    unresolved = root / normalized
    # Resolve the parent chain to reject directory symlink escapes, but retain
    # the final component so a checkpointed symlink is inspected/restored as a
    # link rather than following it to its destination.
    candidate = unresolved.parent.resolve(strict=False) / unresolved.name
    try:
        candidate.relative_to(root)
    except ValueError:
        raise ChangeLedgerError("Checkpoint path escapes the workspace.") from None
    return candidate


def _normalize_scope_paths(root: Path, paths: Iterable[object]) -> tuple[str, ...]:
    normalized_paths: set[str] = set()
    for raw in paths:
        value = str(raw or "").replace("\\", "/").strip()
        if not value or "\0" in value:
            continue  # No file can have a name with this sign.
        candidate_path = Path(value)
        if candidate_path.is_absolute():
            raise ChangeLedgerError("Checkpoint paths must be workspace-relative.")
        parts = tuple(part for part in value.split("/") if part not in {"", "."})
        if not parts or any(part == ".." for part in parts):
            raise ChangeLedgerError("Checkpoint paths must identify entries inside the workspace.")
        normalized = "/".join(parts)
        _safe_workspace_path(root, normalized)
        normalized_paths.add(normalized)
    return tuple(sorted(normalized_paths))


def _saved_state(base: Checkpoint | _TurnStart | None) -> tuple[str | None, tuple[str, ...]]:
    """The commit or tree of a saved state, and what in it no checkpoint can restore."""

    if base is None:
        return None, ()
    if isinstance(base, Checkpoint):
        return base.commit_oid, base.non_revertible_paths
    return base.tree_oid, base.staged.non_revertible_paths


def _with_own_names(root: Path, paths: tuple[str, ...]) -> tuple[str, ...]:
    """``paths``, and for one that leads through a link the place in the project where it ends."""

    return tuple(sorted({name for path in paths for name in (path, _own_name(root, path))}))


def _own_name(root: Path, rel_path: str) -> str:
    try:
        return _safe_workspace_path(root, rel_path).relative_to(root).as_posix()
    except (OSError, ValueError, ChangeLedgerError):
        return rel_path  # No file can have this name, or it is not the project's.


def _with_folders(names: Iterable[str]) -> set[str]:
    """``names`` and every folder they are in."""

    result: set[str] = set()
    for name in names:
        name = name.rstrip("/")
        while name and name not in result:
            result.add(name)
            name = name.rpartition("/")[0]
    return result


def _disk_ignores_capitals(folder: Path) -> bool:
    """Whether the disk takes a name in other capitals for the same file."""

    other = "".join(letter.swapcase() if letter.isascii() else letter for letter in folder.name)
    if other == folder.name:
        return os.name == "nt"
    try:
        return os.path.samefile(folder, folder.with_name(other))
    except OSError:
        return False


def _is_folder(path: Path) -> bool:
    # Path.is_dir() raises for a name that is too long or lies in a folder nobody may look into.
    return os.path.isdir(path) and not os.path.islink(path)


def _record_paths(records: tuple[ChangeRecord, ...]) -> tuple[str, ...]:
    paths: set[str] = set()
    for record in records:
        paths.add(record.path)
        if record.previous_path:
            paths.add(record.previous_path)
    return tuple(sorted(paths))


def _chosen_records(
    records: tuple[ChangeRecord, ...], only: Iterable[str] | None
) -> tuple[ChangeRecord, ...]:
    if only is None:
        return records
    chosen = set(only)
    found = tuple(record for record in records if record.path in chosen)
    if not found or {record.path for record in found} != chosen:
        raise ChangeLedgerError("Choose files that this checkpoint changed.")
    return found


def _folders_above(path: str) -> list[str]:
    parts = path.split("/")
    return ["/".join(parts[:end]) for end in range(1, len(parts))]


def _batches(paths: list[str], size: int = _BATCH_FILES) -> list[list[str]]:
    return [paths[index : index + size] for index in range(0, len(paths), size)]


def _atomic_write(path: Path, data: bytes, *, mode: int | None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(temporary_path, mode)
        os.replace(temporary_path, path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _restored_permissions(*, executable: bool, replaced: Path | None) -> int | None:
    """Who may use a restored file: those who could use the one it replaces.

    A checkpoint knows only whether a file can be run. ``None`` when nothing is there to go by:
    the file then gets what every new file of this person gets."""
    if replaced is not None and os.name != "nt":
        info = replaced.lstat()
        if stat.S_ISREG(info.st_mode):
            permissions = stat.S_IMODE(info.st_mode) & 0o777
            if bool(permissions & stat.S_IXUSR) == executable:
                return permissions
            if executable:
                return permissions | (permissions & 0o444) >> 2
            return permissions & ~0o111
    return None


def _stage_file(target: Path, data: bytes, *, mode: int | None, executable: bool) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    # The system takes away from the wide rights what this person's new files never have.
    first = 0o600 if mode is not None else 0o777 if executable else 0o666

    def create(name: str, flags: int) -> int:
        return os.open(name, flags, first)

    staged = _free_name(target, "staged")
    try:
        with open(staged, "xb", opener=create) as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            os.chmod(staged, mode)
        return staged
    except FileExistsError:
        raise
    except Exception:
        staged.unlink(missing_ok=True)
        raise


def _free_name(target: Path, purpose: str) -> Path:
    """An unused name beside ``target``. Nothing is made there: an end here leaves nothing."""

    while True:
        ending = f".{secrets.token_hex(4)}.{purpose}"
        path = target.with_name(_private_name(target.name, ending))
        if not os.path.lexists(path):
            return path


def _is_copy_of(name: str, candidate: str, purpose: str) -> bool:
    """Whether ``candidate`` is a name that ``_free_name`` gives beside the file ``name``."""

    ending = re.search(rf"\.[a-z0-9_]{{8}}\.{purpose}\Z", candidate)
    return ending is not None and candidate == _private_name(name, ending.group())


def _publish_entry_no_replace(source: Path, target: Path) -> bool:
    """Publish ``source`` at an unclaimed name and consume it on success.

    ``False`` means only that another writer already owns ``target``. Other
    filesystem failures must remain distinguishable so restore callers keep
    the displaced recovery entry instead of treating an I/O failure as a
    harmless compare-and-swap miss.
    """

    try:
        info = source.lstat()
        if stat.S_ISREG(info.st_mode):
            try:
                os.link(source, target, follow_symlinks=False)
            except FileExistsError:
                raise
            except OSError:
                _rename_no_replace(source, target)
        elif stat.S_ISLNK(info.st_mode):
            os.symlink(os.readlink(source), target)
        else:
            raise ChangeLedgerError("Unsupported checkpoint recovery entry type.")
    except FileExistsError:
        return False
    _discard(source, stays=target)
    return True


def _discard(path: Path, *, stays: Path | None = None) -> None:
    """Remove ``path``. Windows removes no file that is marked read-only, so the mark goes first.

    The mark is the file's, not the name's: ``stays``, another name of it, gets the mark back.
    """

    try:
        path.unlink(missing_ok=True)
    except PermissionError:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode) or mode & stat.S_IWRITE:
            raise
        os.chmod(path, mode | stat.S_IWRITE)
        try:
            path.unlink()
        except OSError:
            os.chmod(path, mode)
            raise
        if stays is not None:
            os.chmod(stays, mode)


def _discard_moved_aside(copies: Iterable[Path]) -> None:
    """Remove what was moved aside, once the project is whole again.

    On Windows a virus scanner opens a file that was just moved, and then it can't be removed. The
    scanner lets go in a moment. A copy that is still held after a second stays, and doesn't keep
    any later turn from its restore point.
    """

    held = list(copies)
    for pause in (0.0, 0.1, 0.3, 0.6):
        if pause:
            time.sleep(pause)
        still: list[Path] = []
        for copy in held:
            try:
                _discard(copy)
            except OSError:
                still.append(copy)
        held = still
        if not held:
            return


def _rename_no_replace(source: Path, target: Path) -> None:
    """For drives without hard links: USB sticks (FAT, exFAT) and some network folders."""

    claimed = os.name != "nt"  # Windows refuses a taken name by itself; others would replace it.
    if claimed:
        os.close(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
    try:
        os.rename(source, target)
    except BaseException:  # also an interrupt: an empty file must not stay behind as the content
        if claimed and os.path.lexists(source):
            target.unlink(missing_ok=True)
        raise


def _settled(found: os.stat_result, looked_at: int) -> bool:
    """Whether a file described by ``found`` shows by its times each change after ``looked_at``."""
    return looked_at - max(found.st_mtime_ns, found.st_ctime_ns) > _SETTLED_NS


def _stat_fingerprint(value: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        int(getattr(value, "st_dev", 0)),
        int(getattr(value, "st_ino", 0)),
        int(value.st_size),
        int(getattr(value, "st_mtime_ns", int(value.st_mtime * 1_000_000_000))),
        int(getattr(value, "st_ctime_ns", int(value.st_ctime * 1_000_000_000))),
        int(value.st_mode),
    )


def _remove_empty_parents(path: Path, *, stop: Path) -> None:
    current = path
    while current != stop:
        try:
            current.rmdir()
        except OSError:
            return
        current = current.parent


__all__ = [
    "ChangeLedger",
    "ChangeLedgerBusyError",
    "ChangeLedgerError",
    "ChangeRecord",
    "Checkpoint",
    "StaleWorkspaceError",
]
