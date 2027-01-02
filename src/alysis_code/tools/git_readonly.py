"""Git inspection without chdir, child programs, index refreshes or scratch files.

The Windows MXC read-only filesystem rejects Git for Windows' directory opens.
Keep the same OS boundary and read Git objects/index directly instead. This module
is used only by the fixed contained reader; mutations still use the command runner.
Do not use porcelain.diff: it materializes the index tree in the object database.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
from collections import Counter, defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from dulwich.annotate import annotate_lines
from dulwich.config import ConfigFile, StackedConfig
from dulwich.filters import FilterBlobNormalizer, FilterContext, FilterRegistry
from dulwich.index import (
    EXTENDED_FLAG_INTEND_TO_ADD,
    ConflictedIndexEntry,
    changes_from_tree,
    cleanup_mode,
)
from dulwich.object_store import MemoryObjectStore, iter_tree_contents
from dulwich.objects import S_ISGITLINK, Blob, Commit, Tree
from dulwich.objectspec import AmbiguousShortId, parse_commit
from dulwich.patch import write_object_diff
from dulwich.porcelain import get_untracked_paths
from dulwich.repo import Repo

from ..config import ConfigError
from ..git_native import (
    READER_SETTINGS,
    UNREAD_SETTINGS,
    line_end_settings,
    unread_settings_error,
)
from ..line_matching import LineMatcher
from ..sensitive_paths import secret_files_note, sensitive_path_category
from .git import SECRET_CHANGES_NOTE, GitError, _clip_text, _resolve_git_path


def write_blob_diff(output, old, new):
    # Memory-only objects retain binary diff handling without writing blobs to
    # .git/objects or using a temporary directory in the user's project.
    store = MemoryObjectStore()
    for item in (old, new):
        if item[2] is not None:
            store.add_object(item[2])
    write_object_diff(
        output,
        store,
        (old[0], old[1], old[2].id if old[2] else None),
        (new[0], new[1], new[2].id if new[2] else None),
    )


# The settings from outside the repository that this process was given (``given_settings``).
_given: ContextVar[dict[str, str | list[str]] | None] = ContextVar(
    "git_settings_given", default=None
)
# A place where no file is. Without a home folder, "~/.gitconfig" is a file of the project.
_NO_FILE = os.fspath(Path(__file__).with_name("no-git-settings"))


@contextmanager
def given_settings(values):
    """Go by these settings, which the launcher read, for all that a repository doesn't set.

    The contained process can read neither the settings of the person's Git nor their own. It
    looks for none: what it found would be the engine's Git or a file in the project.
    """
    if (
        not isinstance(values, dict)
        or set(values) - READER_SETTINGS - {UNREAD_SETTINGS}
        or not all(
            isinstance(value, list if name == UNREAD_SETTINGS else str)
            for name, value in values.items()
        )
    ):
        raise ValueError("Invalid Git settings")
    nowhere = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": _NO_FILE,
        "XDG_CONFIG_HOME": _NO_FILE,
    }
    before = {name: os.environ.get(name) for name in (*nowhere, "GIT_CONFIG_SYSTEM")}
    token = _given.set(values)
    os.environ.pop("GIT_CONFIG_SYSTEM", None)
    os.environ.update(nowhere)
    try:
        yield
    finally:
        _given.reset(token)
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _config(repo):
    """The repository's own settings, then the person's, then those of their Git."""
    stack = repo.get_config_stack()
    given = _given.get()
    if given is None:
        if os.name != "nt":
            return stack
        given = line_end_settings()
        if unread := given.get(UNREAD_SETTINGS):
            # Without given settings, files are stored as well: no place for a note.
            raise ConfigError(unread_settings_error(unread))
    outside = ConfigFile()
    for key in given.keys() & READER_SETTINGS:
        section, name = key.encode().split(b".")
        outside.set((section,), name, given[key].encode())
    return StackedConfig([*stack.backends, outside])


def unread_settings_note():
    """What to say beside an answer that compared the files on disk without these settings."""
    unread = (_given.get() or {}).get(UNREAD_SETTINGS)
    if not unread:
        return {}
    return {
        "settings_note": f"{unread_settings_error(unread)} Without them, this answer can be "
        "wrong about files that differ in their line ends only."
    }


def _is_on(value):
    """Whether Git takes this value of a setting for "true": these words and any number but 0."""
    value = value.lower()
    number = value.lstrip(b"+-")
    return int(number) != 0 if number.isdigit() else value in (b"true", b"yes", b"on")


def _keeps_links(config):
    """Whether links are links here. ``core.symlinks=false`` keeps them as plain files."""
    try:
        return _is_on(config.get((b"core",), b"symlinks"))
    except KeyError:
        return True


def finds_renames(repo):
    """Whether Git shows a deleted and a new file with much the same text as one renamed file."""
    try:
        value = _config(repo).get((b"diff",), b"renames").lower()
    except KeyError:
        return True
    return _is_on(value) or value in (b"copy", b"copies")


class _InspectionFilters(FilterRegistry):
    def get_eol_config(self):
        eol, autocrlf, _safecrlf = super().get_eol_config()
        # Git complains about line ends that wouldn't come back (core.safecrlf) only when it
        # stores a file, never when it looks at one.
        return eol, b"true" if _is_on(autocrlf) else autocrlf, b"false"

    def get_driver(self, name):
        # Even a driver called "text" can be configured by a repository. Never
        # construct an external-process or LFS driver in an inspection worker.
        configured = False
        for key in (b"clean", b"process", b"smudge"):
            try:
                configured |= bool(self.config.get((b"filter", name.encode()), key))
            except KeyError:
                pass
        if name != "text" or configured:
            raise GitError(
                "git_content_filter_required: This path needs a content filter; inspect it through an explicitly approved command."
            )
        return super().get_driver(name)


class _InspectionNormalizer(FilterBlobNormalizer):
    def checkin_normalize(self, blob, path):
        self._on_disk = blob
        return super().checkin_normalize(blob, path)

    def _index_has_crlf(self, path):
        try:
            return super()._index_has_crlf(path)
        except KeyError:
            # The stored text isn't here: a partial clone fetches it when it is needed. Only a
            # file that still has exactly this text could owe its Windows line ends to it.
            entry = self._index[path]
            stored = entry.this if isinstance(entry, ConflictedIndexEntry) else entry
            return stored.sha == self._on_disk.id


def _normalizer(repo):
    config = _config(repo)
    return _InspectionNormalizer(
        config,
        repo.get_gitattributes(),
        filter_context=FilterContext(_InspectionFilters(config)),
        # Git leaves the line ends of a file alone that was stored with Windows ones. Without
        # the index every such file would count as changed.
        repo=repo,
    )


def _read_past_a_held_commondir() -> None:
    """Let this library open a repository while the engine holds its ``commondir`` name.

    While a Git command runs on Windows, the engine keeps the names that
    decide what a later Git runs from being created
    (``_windows_git_reservations.HeldNames``). Windows refuses to open such a
    name. Git takes that as "not there". This library takes it as an error,
    wherever it opens a repository, and every inspection would fail for as
    long as a commit runs. Only a Git directory that has its objects is read
    without the file: the Git directory of a linked worktree cannot do
    without it.
    """
    lookup = Repo.get_named_file
    if getattr(lookup, "reads_past_a_held_name", False):
        return

    def get_named_file(self, path, basedir=None):
        try:
            return lookup(self, path, basedir)
        except PermissionError:
            if (
                path == "commondir"
                and basedir is None
                and os.path.isdir(os.path.join(self.controldir(), "objects"))
            ):
                return None
            raise

    get_named_file.reads_past_a_held_name = True
    Repo.get_named_file = get_named_file


if os.name == "nt":
    _read_past_a_held_commondir()


def _open(root):
    # Discovery remains inside the granted tree. External worktree/object paths
    # are still governed by the OS sandbox, never granted by this reader.
    try:
        return Repo.discover(str(root))
    except Exception as exc:
        from dulwich.errors import NotGitRepository

        if isinstance(exc, NotGitRepository):
            raise GitError("not a git repository") from exc
        raise


def _path(repo, root, path):
    if path is None:
        return None
    relative = _resolve_git_path(root, path)
    return (Path(root) / relative).relative_to(Path(repo.path)).as_posix().encode("utf-8")


def _matches(path, selected):
    """Whether ``path`` is ``selected``, one of several, or in such a folder; ``None`` takes all."""
    if isinstance(selected, list):
        return any(_matches(path, one) for one in selected)
    if selected is None or selected == b".":
        return True
    return path == selected or path.startswith(selected.rstrip(b"/") + b"/")


def _is_secret(secret_files, *names):
    """Whether a changed file may hold secrets; it is then noted in ``secret_files``, if given."""
    if secret_files is None:
        return False
    found = [name for name in names if name and sensitive_path_category(os.fsdecode(name))]
    secret_files.update(name.decode("utf-8", "replace") for name in found)
    return bool(found)


class _Texts:
    """Some files, to find another that shares at least half of its text with one of them, as when
    one was made from the other.

    Each is read once and its lines are kept, as a moved folder can hold thousands of files.
    """

    def __init__(self, store, shas):
        self.store = store
        self.sizes = {}
        self.lines = defaultdict(list)  # which files have a line, and how often
        for sha in shas:
            if sha not in self.sizes:
                text = self._read(sha)
                self.sizes[sha] = len(text)
                for line, count in Counter(text.splitlines(keepends=True)).items():
                    self.lines[line].append((sha, count))

    def _read(self, sha):
        found = self.store[sha] if sha in self.store else None
        return found.data if isinstance(found, Blob) else b""  # a submodule has no text

    def has_like(self, sha):
        if sha in self.sizes:
            return True
        if not self.sizes:
            return False
        text = self._read(sha)
        size = len(text)
        if not text or not any(size <= 2 * other <= 4 * size for other in self.sizes.values()):
            return False
        shared = Counter()
        for line, count in Counter(text.splitlines(keepends=True)).items():
            for other, times in self.lines.get(line, ()):
                shared[other] += len(line) * min(count, times)
        return any(2 * part >= max(size, self.sizes[other]) for other, part in shared.items())


def _without_secrets(store, changes, selected, secret_files):
    """The changes of files in ``selected``, without those of files that may hold secrets.

    A file renamed from or to such a name is left out under both names, as with Git itself: one
    of them alone would show the whole text as new or deleted. The other name need not be in
    ``selected``.
    """
    left_out, others = [], []
    for change in changes:
        if not _matches(change[0][1] or change[0][0], selected):
            if secret_files is not None and _is_secret(set(), *change[0]):
                left_out.append(change)
        elif _is_secret(secret_files, *change[0]):
            left_out.append(change)
        else:
            others.append(change)
    came = _Texts(store, [shas[1] for (old, _new), _modes, shas in left_out if old is None])
    went = _Texts(store, [shas[0] for (_old, new), _modes, shas in left_out if new is None])
    for change in others:
        (old, new), (old_mode, new_mode), (old_sha, new_sha) = change
        if S_ISGITLINK(new_mode or old_mode):  # it has no text, and "-dirty" may end its name
            yield change
            continue
        if (new is None and came.has_like(old_sha)) or (old is None and went.has_like(new_sha)):
            secret_files.add((new or old).decode("utf-8", "replace"))
            continue
        yield change


def _quoted(path):
    value = os.fsdecode(path)
    return json.dumps(value, ensure_ascii=False) if any(c in value for c in '\n\r\t"\\') else value


def _head(repo):
    refs, sha = repo.refs.follow(b"HEAD")
    if sha is None:
        return None
    value = repo[sha]
    if not isinstance(value, Commit):
        raise GitError("HEAD does not refer to a commit")
    return value


def _work_blob(repo, path, entry, normalizer, depth=0):
    full = Path(repo.path) / os.fsdecode(path)
    try:
        info = full.lstat()
    except FileNotFoundError:
        return None, None
    if S_ISGITLINK(entry.mode) and stat.S_ISDIR(info.st_mode):
        if depth >= 32:
            raise GitError("Submodule nesting exceeds the inspection limit")
        # An uninitialized submodule is not a deleted tracked file. Open only
        # this exact submodule, never discover its parent as its own repository.
        if not (full / ".git").exists():
            return entry.mode, SimpleNamespace(id=entry.sha, submodule="S...")
        with Repo(str(full)) as child:
            child_head = _head(child)
            sha = child_head.id if child_head else entry.sha
        status = git_status(root=full, depth=depth + 1)["status"].splitlines()[1:]
        dirty = any(not line.startswith("?? ") for line in status)
        untracked = any(line.startswith("?? ") for line in status)
        flags = (
            "S"
            + ("C" if sha != entry.sha else ".")
            + ("M" if dirty else ".")
            + ("U" if untracked else ".")
        )
        return entry.mode, SimpleNamespace(
            id=sha + (b"-dirty" if dirty or untracked else b""), submodule=flags
        )
    if stat.S_ISDIR(info.st_mode):
        return None, None
    if stat.S_ISLNK(info.st_mode):
        return 0o120000, Blob.from_string(os.fsencode(os.readlink(full)))
    if not stat.S_ISREG(info.st_mode):
        raise GitError(f"Cannot inspect special file: {os.fsdecode(path)}")
    data = full.read_bytes()
    if stat.S_ISLNK(entry.mode) and not _keeps_links(normalizer.config_stack):
        return entry.mode, Blob.from_string(data)
    mode = 0o100755 if info.st_mode & stat.S_IXUSR else 0o100644
    if stat.S_ISREG(entry.mode) and not normalizer.config_stack.get_boolean(
        b"core", b"filemode", True
    ):
        mode = entry.mode
    return mode, normalizer.checkin_normalize(Blob.from_string(data), path)


def git_status(
    *, root: Path, porcelain_v2=False, untracked_files="normal", branch_header=True, depth=0
):
    with _open(root) as repo:
        index = repo.open_index()
        head = _head(repo)
        refs, _ = repo.refs.follow(b"HEAD")
        branch = refs[-1].removeprefix(b"refs/heads/").decode("utf-8", "replace")
        heading = branch if branch != "HEAD" else "HEAD (no branch)"
        if head is None:
            heading = "No commits yet on " + heading
        states = {}
        conflicts = {p: e for p, e in index.iteritems() if isinstance(e, ConflictedIndexEntry)}
        # changes_from_tree cannot represent unmerged entries. Compare the
        # nonconflicted view in memory; never flush or rewrite the index.
        from dulwich.index import Index

        clean = Index(index.path, read=False)
        for p, e in index.iteritems():
            if p not in conflicts:
                clean[p] = e
        for (old, new), (oldmode, newmode), _ in clean.changes_from_tree(
            repo.object_store, head.tree if head else None
        ):
            path = new or old
            if path in conflicts:
                continue
            letter = (
                "A"
                if old is None
                else "D"
                if new is None
                else "T"
                if stat.S_IFMT(oldmode) != stat.S_IFMT(newmode)
                else "M"
            )
            states[path] = [letter, " "]
        normalizer = _normalizer(repo)
        for path, entry in clean.iteritems():
            mode, blob = _work_blob(repo, path, entry, normalizer, depth)
            if blob is None:
                states.setdefault(path, [" ", " "])[1] = "D"
            elif blob.id != entry.sha or mode != entry.mode:
                states.setdefault(path, [" ", " "])[1] = (
                    "T" if stat.S_IFMT(mode) != stat.S_IFMT(entry.mode) else "M"
                )
        for path, entry in conflicts.items():
            present = (entry.ancestor is not None, entry.this is not None, entry.other is not None)
            states[path] = {
                (True, True, True): "UU",
                (False, True, True): "AA",
                (True, True, False): "UD",
                (True, False, True): "DU",
                (True, False, False): "DD",
                (False, True, False): "AU",
                (False, False, True): "UA",
            }[present]
        untracked = (
            sorted(
                get_untracked_paths(
                    repo.path,
                    repo.path,
                    index,
                    exclude_ignored=True,
                    untracked_files=untracked_files,
                )
            )
            if untracked_files != "no"
            else []
        )
        untracked = [
            os.fsencode(path).replace(b"\\", b"/") if os.name == "nt" else os.fsencode(path)
            for path in untracked
        ]
        gitlinks = [path for path, entry in clean.iteritems() if S_ISGITLINK(entry.mode)]
        untracked = [
            path
            for path in untracked
            if not any(
                path.rstrip(b"/") == link or path.startswith(link + b"/") for link in gitlinks
            )
        ]
        if porcelain_v2:
            zero = "0" * 40
            lines = (
                [
                    "# branch.oid " + (head.id.decode() if head else "(initial)"),
                    "# branch.head " + (branch if branch != "HEAD" else "(detached)"),
                ]
                if branch_header
                else []
            )
            for path in sorted(states):
                xy = "".join(states[path]).replace(" ", ".")
                if path in conflicts:
                    entry = conflicts[path]
                    entries = [entry.ancestor, entry.this, entry.other]
                    current = entry.this or entry.other or entry.ancestor
                    mode, _ = _work_blob(repo, path, current, normalizer, depth)
                    modes = " ".join(f"{item.mode:06o}" if item else "000000" for item in entries)
                    hashes = " ".join(item.sha.decode() if item else zero for item in entries)
                    lines.append(f"u {xy} N... {modes} {mode or 0:06o} {hashes} {_quoted(path)}")
                    continue
                entry = clean[path] if path in clean else None
                try:
                    oldmode, oldsha = (
                        repo[head.tree].lookup_path(repo.object_store.__getitem__, path)
                        if head
                        else (0, zero.encode())
                    )
                except KeyError:
                    oldmode, oldsha = 0, zero.encode()
                mode, blob = (
                    _work_blob(repo, path, entry, normalizer, depth) if entry else (None, None)
                )
                sub = getattr(
                    blob, "submodule", "S..." if entry and S_ISGITLINK(entry.mode) else "N..."
                )
                lines.append(
                    f"1 {xy} {sub} {oldmode:06o} {entry.mode if entry else 0:06o} {mode or 0:06o} {oldsha.decode()} {entry.sha.decode() if entry else zero} {_quoted(path)}"
                )
            lines += ["? " + _quoted(path) for path in untracked]
            return {"status": "\n".join(lines) + ("\n" if lines else ""), **unread_settings_note()}
        lines = ["## " + heading] if branch_header else []
        lines += ["".join(states[p]) + " " + _quoted(p) for p in sorted(states)]
        lines += ["?? " + _quoted(p) for p in untracked]
        return {"status": "\n".join(lines) + "\n", **unread_settings_note()}


@dataclass(frozen=True)
class FileChange:
    """One changed file. ``patch`` is what ``git diff`` prints for it."""

    path: bytes
    status: str
    old_mode: int | None
    new_mode: int | None
    patch: bytes

    @classmethod
    def between(cls, old, new, patch):
        """``old`` and ``new`` are (path, mode), without a path where there is no such file."""
        (old_path, old_mode), (new_path, new_mode) = old, new
        if old_path is None:
            status = "A"
        elif new_path is None:
            status = "D"
        else:
            status = "T" if stat.S_IFMT(old_mode) != stat.S_IFMT(new_mode) else "M"
        return cls(new_path or old_path, status, old_mode, new_mode, patch)

    def line_counts(self):
        """The added and removed lines, or None for a file that isn't text."""
        lines = iter(self.patch.splitlines())
        for line in lines:
            if line.startswith(b"Binary files "):
                return None
            if line.startswith(b"@@"):
                break
        kinds = Counter(line[:1] for line in lines)
        return kinds[b"+"], kinds[b"-"]


def _as_git_shows_it(attributes, path, patch):
    """The patch without its lines if the file is no text for Git (``-diff``)."""
    said = attributes.match_path(path)
    if said.get(b"diff", said.get(b"binary") is not True) is not False:
        return patch
    head, found, names = patch.partition(b"\n--- ")
    if not found:
        return patch
    old, new = names.split(b"\n", 2)[:2]
    names = old.rstrip(b"\t") + b" and " + new.removeprefix(b"+++ ").rstrip(b"\t")
    return head + b"\nBinary files " + names + b" differ\n"


def _stored_changes(store, attributes, changes, selected, secret_files):
    """The files among ``changes`` between two trees, whose texts are all in ``store``."""
    for (old, new), (oldmode, newmode), (oldsha, newsha) in _without_secrets(
        store, changes, selected, secret_files
    ):
        output = io.BytesIO()
        write_object_diff(output, store, (old, oldmode, oldsha), (new, newmode, newsha))
        patch = output.getvalue()
        if newsha is not None and newsha.endswith(b"-dirty"):  # a changed submodule
            patch = _without_index_line(patch)
        patch = _as_git_shows_it(attributes, new or old, patch)
        yield FileChange.between((old, oldmode), (new, newmode), patch)


def _without_index_line(patch):
    return b"".join(
        line for line in patch.splitlines(keepends=True) if not line.startswith(b"index ")
    )


def _unmerged(path):
    return FileChange(path, "U", None, None, b"* Unmerged path " + path + b"\n")


def _changes_since(repo, commit, selected, secret_files):
    """What the files on disk have that ``commit`` hasn't, for the files Git knows."""
    index = repo.open_index()
    before = {
        item.path: (item.mode, item.sha)
        for item in iter_tree_contents(repo.object_store, commit.tree)
    }
    normalizer = _normalizer(repo)
    texts = MemoryObjectStore()
    changes = []
    for path in sorted({*before, *index.paths()}):
        if not _matches(path, selected):
            continue
        entry = index[path] if path in index else None
        if isinstance(entry, ConflictedIndexEntry):
            entry = entry.this
        mode, blob = _work_blob(repo, path, entry, normalizer) if entry else (None, None)
        old_mode, old_sha = before.get(path, (None, None))
        new_sha = blob.id if blob is not None else None
        if (old_mode, old_sha) == (mode, new_sha):
            continue
        if old_sha is not None and not S_ISGITLINK(old_mode):
            texts.add_object(repo[old_sha])
        if isinstance(blob, Blob):
            texts.add_object(blob)
        names = (path if old_sha else None, path if new_sha else None)
        changes.append((names, (old_mode, mode), (old_sha, new_sha)))
    yield from _stored_changes(texts, repo.get_gitattributes(), changes, selected, secret_files)


def _index_changes(repo, base):
    """What the index has that the tree of ``base`` hasn't, without files in a conflict.

    A file that was only announced (``git add -N``) isn't in the index yet.
    """
    index = repo.open_index()
    kept = {}
    unknown = set()
    for path, entry in index.iteritems():
        if isinstance(entry, ConflictedIndexEntry):
            unknown.add(path)
        elif not entry.extended_flags & EXTENDED_FLAG_INTEND_TO_ADD:
            kept[path] = (entry.sha, cleanup_mode(entry.mode))
    changes = changes_from_tree(
        kept, kept.__getitem__, repo.object_store, base.tree if base else None
    )
    changes = [change for change in changes if (change[0][1] or change[0][0]) not in unknown]
    return sorted(changes, key=lambda change: change[0][1] or change[0][0]), unknown


def _renamed_from_secrets(repo, since):
    """The files that got another name since the last commit, from or to one of a secret file.

    Their text may be the secret one, whatever was changed in them since. The same goes for a
    new name since the older commit ``since``, if the changes are counted from there.
    """
    head = _head(repo)
    bases = {base.tree if base else None: base for base in (head, since or head)}
    renamed = set()
    for base in bases.values():
        changes, _ = _index_changes(repo, base)
        if any(_is_secret(set(), *names) for names, _modes, _shas in changes):
            shown = _without_secrets(repo.object_store, changes, None, set())
            shown = {names for names, _modes, _shas in shown}
            renamed.update(name for names, _, _ in changes if names not in shown for name in names)
    return renamed - {None}


def file_changes(repo, *, staged=False, since=None, until=None, selected=None, secret_files=None):
    """The changed files, as ``git diff`` finds them.

    Without a commit, the files on disk are compared with the index, or the index with HEAD if
    ``staged``. ``since`` takes the place of either, ``until`` that of the files on disk.
    ``secret_files``, if given, takes the names of those left out because they may hold secrets.
    """
    attributes = repo.get_gitattributes()
    if until is not None:
        changes = repo.object_store.tree_changes(since.tree, until.tree)
        yield from _stored_changes(repo.object_store, attributes, changes, selected, secret_files)
        return
    if staged:
        changes, unmerged = _index_changes(repo, since or _head(repo))
        yield from (_unmerged(path) for path in sorted(unmerged) if _matches(path, selected))
        found = _stored_changes(repo.object_store, attributes, changes, selected, secret_files)
    else:
        found = _changes_on_disk(repo, since, selected, secret_files)
    # The staged changes since the last commit show both names of a file by themselves.
    in_view = secret_files is None or (staged and since is None)
    renamed = set() if in_view else _renamed_from_secrets(repo, since)
    for change in found:
        if change.path in renamed and change.status != "U":
            secret_files.add(change.path.decode("utf-8", "replace"))
        else:
            yield change


def _changes_on_disk(repo, since, selected, secret_files):
    if since is not None:
        yield from _changes_since(repo, since, selected, secret_files)
        return
    index = repo.open_index()
    normalizer = _normalizer(repo)
    attributes = repo.get_gitattributes()
    # Announced files are new here, and one of them can be a secret file under another name.
    texts = MemoryObjectStore()
    one_sided = []
    for path, entry in index.iteritems():
        if not _matches(path, selected):
            continue
        if isinstance(entry, ConflictedIndexEntry):
            yield _unmerged(path)
            entry = entry.this
            if entry is None:
                continue
        mode, blob = _work_blob(repo, path, entry, normalizer)
        announced = bool(entry.extended_flags & EXTENDED_FLAG_INTEND_TO_ADD)
        if announced and isinstance(blob, Blob):
            texts.add_object(blob)
            one_sided.append(((None, path), (None, mode), (None, blob.id)))
            continue
        if blob is not None and blob.id == entry.sha and mode == entry.mode:
            continue
        if _is_secret(secret_files, path):
            if blob is None and entry.sha in repo.object_store:
                texts.add_object(repo[entry.sha])
                one_sided.append(((path, None), (entry.mode, None), (entry.sha, None)))
            continue
        output = io.BytesIO()
        if S_ISGITLINK(entry.mode):
            submodule_store = MemoryObjectStore()
            if isinstance(blob, Blob):
                submodule_store.add_object(blob)
            old = (path, entry.mode, entry.sha)
            if blob and not S_ISGITLINK(mode):
                nothing = (None, None, None)
                write_object_diff(output, submodule_store, old, nothing)
                write_object_diff(output, submodule_store, nothing, (path, mode, blob.id))
            else:
                new = (path, mode, blob.id) if blob else (None, None, None)
                write_object_diff(output, submodule_store, old, new)
            patch = output.getvalue()
            if blob and blob.id == entry.sha + b"-dirty":
                patch = _without_index_line(patch)
        else:
            write_blob_diff(
                output,
                (path, entry.mode, repo[entry.sha]),
                (path, mode, blob) if blob else (None, None, None),
            )
            patch = _as_git_shows_it(attributes, path, output.getvalue())
        yield FileChange.between((path, entry.mode), (path if blob else None, mode), patch)
    yield from _stored_changes(texts, attributes, one_sided, None, secret_files)


def git_diff(*, root: Path, path=None, staged=False, offset=0, diff_id=None, without_secrets=False):
    if type(staged) is not bool:
        raise GitError("staged must be a boolean")
    if type(offset) is not int or offset < 0:
        raise GitError("offset must be a non-negative integer")
    if offset and not diff_id:
        raise GitError("Pass the previous page's diff_id when continuing a diff.")
    secret_files = set() if without_secrets else None
    with _open(root) as repo:
        changes = file_changes(
            repo, staged=staged, selected=_path(repo, root, path), secret_files=secret_files
        )
        value = b"".join(change.patch for change in changes).decode("utf-8", "replace")
    current = hashlib.sha256(value.encode("utf-8")).hexdigest()
    if diff_id is not None and diff_id != current:
        raise GitError("The diff changed between pages. Restart with offset=0 and no diff_id.")
    end = min(offset + 20000, len(value))
    return {
        "view": "staged" if staged else "unstaged",
        "diff_id": current,
        "offset": offset,
        "next_offset": end if end < len(value) else None,
        "total_chars": len(value),
        "truncated": end < len(value),
        **secret_files_note(secret_files or (), instead=SECRET_CHANGES_NOTE),
        **({} if staged else unread_settings_note()),
        "diff": value[offset:end],
    }


def _revision(repo, name):
    if name.startswith("-") or "\0" in name:
        raise GitError("invalid revision")
    if re.match(r"@(?:[~^]|$)", name):  # short for HEAD
        name = "HEAD" + name[1:]
    match = re.fullmatch(r"(.+?)([~^])(\d*)", name)
    try:
        if match:
            commit = _revision(repo, match[1])
            count = int(match[3] or "1")
            for _ in range(count if match[2] == "~" else min(count, 1)):
                commit = repo[commit.parents[0 if match[2] == "~" else count - 1]]
            return commit
        # As bytes: from text the library takes only ASCII, and branches have names in any alphabet.
        return parse_commit(repo, name.encode("utf-8", "surrogateescape"))
    except (AmbiguousShortId, KeyError, ValueError, IndexError) as exc:
        raise GitError("invalid revision") from exc


def _tree_or_revision(repo, name):
    """What can be compared: a commit, or a tree, which stands for itself."""
    try:
        return _revision(repo, name)
    except GitError:
        found = None
        if re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", name) and name.encode() in repo.object_store:
            found = repo[name.encode()]
        if not isinstance(found, Tree):
            raise
        return SimpleNamespace(tree=found.id)


def _metadata(commit, body_limit=240):
    encoding = (commit.encoding or b"utf-8").decode("ascii", "replace")
    try:
        message = commit.message.decode(encoding, "replace").strip()
        author = commit.author.decode(encoding, "replace")
    except LookupError:
        message = commit.message.decode("utf-8", "replace").strip()
        author = commit.author.decode("utf-8", "replace")
    subject, _, body = message.partition("\n\n")
    name, _, email = author.rpartition(" <")
    excerpt, truncated = _clip_text(body, max_chars=body_limit)
    return {
        "commit": commit.id.decode(),
        "short_commit": commit.id[:7].decode(),
        "author_name": name or author,
        "author_email": email.rstrip(">"),
        "authored_at": datetime.fromtimestamp(
            commit.author_time, timezone(timedelta(seconds=commit.author_timezone))
        ).isoformat(),
        "subject": " ".join(subject.splitlines()),
        "body_excerpt": excerpt,
        "body_truncated": truncated,
    }


def git_history(
    *,
    root: Path,
    mode,
    path=None,
    limit=10,
    ref=None,
    grep=None,
    author=None,
    commit=None,
    start_line=None,
    end_line=None,
    without_secrets=False,
):
    mode = str(mode or "").strip().lower()
    if mode not in {"log", "show", "blame"}:
        raise GitError(f"Unsupported git_history mode: {mode!r}")
    normalized = (
        _resolve_git_path(root, str(path)) if path is not None and str(path).strip() else None
    )
    with _open(root) as repo:
        selected = _path(repo, root, normalized)
        if mode == "log":
            limit = max(1, min(int(limit), 50))
            ref = str(ref or "HEAD").strip() or "HEAD"
            commits = []
            if not (ref == "HEAD" and _head(repo) is None):
                target = _revision(repo, ref)
                for entry in repo.get_walker(
                    include=[target.id], paths=[selected] if selected else None
                ):
                    item = _metadata(entry.commit)
                    if grep and not re.search(
                        str(grep), entry.commit.message.decode("utf-8", "replace")
                    ):
                        continue
                    if author and not re.search(
                        str(author), entry.commit.author.decode("utf-8", "replace")
                    ):
                        continue
                    commits.append(item)
                    if len(commits) > limit:
                        break
            return {
                "mode": mode,
                "path": normalized,
                "limit": limit,
                "ref": ref,
                "grep": str(grep) if grep else None,
                "author": str(author) if author else None,
                "commits": commits[:limit],
                "truncated": len(commits) > limit,
            }
        if mode == "show":
            commit, ref = str(commit or "").strip(), str(ref or "").strip()
            if commit and ref and commit != ref:
                raise GitError("show mode commit and ref must name the same revision")
            if not (commit or ref):
                raise GitError("show mode requires commit or ref")
            target = _revision(repo, commit or ref)
            output = io.BytesIO()
            secret_files = set() if without_secrets else None
            parent = repo[target.parents[0]].tree if target.parents else None
            changes = repo.object_store.tree_changes(parent, target.tree)
            for (old, new), (oldmode, newmode), (oldsha, newsha) in _without_secrets(
                repo.object_store, changes, selected, secret_files
            ):
                write_object_diff(
                    output, repo.object_store, (old, oldmode, oldsha), (new, newmode, newsha)
                )
            excerpt, truncated = _clip_text(
                output.getvalue().decode("utf-8", "replace"), max_chars=6000
            )
            return {
                "mode": mode,
                "path": normalized,
                "commit": _metadata(target, 1200),
                **secret_files_note(secret_files or (), instead=SECRET_CHANGES_NOTE),
                "patch_excerpt": excerpt,
                "patch_truncated": truncated,
                "comparison": "first parent" if target.parents else "empty tree",
            }
        if normalized is None:
            raise GitError("blame mode requires path")
        if start_line is None or end_line is None:
            raise GitError("blame mode requires start_line and end_line")
        if start_line < 1 or end_line < start_line or end_line - start_line + 1 > 200:
            raise GitError("Invalid blame line range (maximum 200 lines)")
        head = _head(repo)
        if head is None:
            raise GitError("No commits yet")
        annotations = annotate_lines(repo.object_store, head.id, selected)
        # Match Git blame's default worktree view, including uncommitted lines.
        current = (Path(repo.path) / os.fsdecode(selected)).read_bytes().splitlines(keepends=True)
        values = [None] * len(current)
        matcher = LineMatcher([line for _, line in annotations], current)
        for block in matcher.get_matching_blocks():
            for i in range(block.size):
                values[block.b + i] = annotations[block.a + i][0][0]
        if start_line > len(current):
            raise GitError("Invalid blame line range")
        lines = []
        for number in range(start_line, min(end_line, len(current)) + 1):
            origin = values[number - 1]
            meta = (
                _metadata(origin)
                if origin
                else {
                    "commit": "0" * 40,
                    "author_name": "Not Committed Yet",
                    "author_email": "not.committed.yet",
                    "subject": "Not Committed Yet",
                }
            )
            content, truncated = _clip_text(
                current[number - 1].decode("utf-8", "replace"), max_chars=240
            )
            lines.append(
                {
                    "line_number": number,
                    "commit": meta["commit"],
                    "short_commit": meta["commit"][:12],
                    "author_name": meta["author_name"],
                    "author_email": meta["author_email"],
                    "summary": meta["subject"],
                    "content": content,
                    "content_truncated": truncated,
                }
            )
        return {
            "mode": mode,
            "path": normalized,
            "start_line": start_line,
            "end_line": lines[-1]["line_number"],
            "lines": lines,
            "truncated": False,
        }
