"""Taking back the names a command reserved in a project.

The Windows sandbox can protect only a name that exists, so an empty entry is
made for every protected name a project does not have (``AGENTS.md``, ``.git``,
...). A foreground command removes its entries when it ends. A background
command could not: another command in the same project may rely on the same
entries, in this engine process or in another one, and nothing recorded who
made what. Its entries therefore stayed for good. In a live run of the
desktop app a task that started a development server left eleven empty
entries in the person's project.

Each background command now leaves a record: one file per command and
project, outside the project, listing the entries the command made with the
identity each was created with. The command holds the file open for as long
as it runs, and Windows refuses to rename a file that is held open, so a
record that can be renamed belongs to a command that has ended, or to an
engine process that is gone. When no record in a project is held any more,
every recorded entry that is still the empty object that was made is removed.

A foreground command removes its entries itself, but an app that stops a task may
end the engine before it gets there. It therefore leaves the same kind of
record while it runs, and the next engine takes the entries back
(``take_back_after_ended_engines``).

The engine can also be ended while it makes the entries, before it can record
what they became. So it first writes down which names are missing and about to be
made. Such a plan is only used when its engine never got to the record of the
entries themselves, and only for entries that are still empty and were made right
after it was written.

Everything here runs while the caller holds the project's lease
(``GitLease``), the mutex every command takes before it makes or removes
entries, so no command is starting or ending in the project meanwhile.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import stat
import time
from pathlib import Path
from typing import TypeVar

from .config import ConfigError

_FOLDER = ("alysis-code", "reservations")
_Entry = tuple[Path, tuple[int, bytes], bool]
_Named = TypeVar("_Named", _Entry, tuple[Path, bool])
# Empty entries made in one go are at most this far apart.
_MADE_TOGETHER_S = 5.0


def records_folder(workspace: Path) -> Path:
    """Where the records of ``workspace`` are kept. Nothing the sandbox can reach."""
    base = Path(os.environ.get("LOCALAPPDATA", ""))
    if not base.is_absolute():
        raise ConfigError("Windows sandbox requires an absolute LOCALAPPDATA")
    name = hashlib.sha256(os.path.normcase(str(workspace)).encode()).hexdigest()[:32]
    return base.joinpath(*_FOLDER, name)


class _HeldRecord:
    """One file of ``records_folder``, held open for as long as its command needs the entries."""

    def __init__(self, workspace: Path, content: bytes, *, durable: bool) -> None:
        self.workspace = workspace
        folder = records_folder(workspace)
        folder.mkdir(parents=True, exist_ok=True)
        self.path = folder / (secrets.token_hex(8) + ".json")
        # Held open until the command has stopped: that is what marks it as running.
        self._handle: int | None = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        try:
            os.write(self._handle, content)
            if durable:
                os.fsync(self._handle)
        except BaseException:
            # A record that may be incomplete must not be acted on later.
            self.discard()
            raise

    def let_go(self) -> None:
        """The command has stopped; its record may now be acted on."""
        if self._handle is not None:
            try:
                os.close(self._handle)
            except OSError:
                pass
            self._handle = None

    def discard(self) -> None:
        """Take the record away unread: the command it was written for never relied on it."""
        self.let_go()
        try:
            self.path.unlink()
        except OSError:
            pass


class BackgroundRecord(_HeldRecord):
    """The entries one running command made in one project."""

    def __init__(self, workspace: Path, entries: list[_Entry], *, durable: bool = True) -> None:
        super().__init__(workspace, _encode(workspace, entries), durable=durable)


class ForegroundRecords:
    """The records of one command that the engine waits for, or that it is starting.

    Not flushed to the disk: they are for an engine that is ended, not for a
    computer that loses power, and every command writes them.
    """

    def __init__(self, workspaces: list[Path]) -> None:
        self.workspaces = workspaces
        self._records: list[BackgroundRecord] = []
        self._plans: list[_HeldRecord] = []

    def plan(self, names: list[tuple[Path, bool]]) -> None:
        """Called with the missing names before any is made. Never fails the command."""
        for workspace, planned in by_project(self.workspaces, names).items():
            if planned:
                try:
                    content = _encode_plan(workspace, planned, time.time())
                    self._plans.append(_HeldRecord(workspace, content, durable=False))
                except (OSError, ConfigError):
                    pass

    def remember(self, entries: list[_Entry]) -> None:
        """Called with the entries as soon as they are made. Never fails the command."""
        for workspace, made in by_project(self.workspaces, entries).items():
            if made:
                try:
                    self._records.append(BackgroundRecord(workspace, made, durable=False))
                except (OSError, ConfigError):
                    pass
        self._discard_plans()

    def close(self, busy: list[_Entry]) -> None:
        """The command has removed its entries, except ``busy``: those are tried again later."""
        for record in self._records:
            if any(path.is_relative_to(record.workspace) for path, _, _ in busy):
                record.let_go()
            else:
                record.discard()
        self._records.clear()
        self._discard_plans()

    def _discard_plans(self) -> None:
        for plan in self._plans:
            plan.discard()
        self._plans.clear()


def _encode(workspace: Path, entries: list[_Entry]) -> bytes:
    return json.dumps(
        {
            "workspace": str(workspace),
            "entries": [
                [str(path), identity[0], identity[1].hex(), directory]
                for path, identity, directory in entries
            ],
        }
    ).encode("utf-8")


def _inside(entry: Path, workspace: Path) -> bool:
    return (
        entry.is_absolute()
        and entry != workspace
        and entry.is_relative_to(workspace)
        and ".." not in entry.parts
    )


def _decode(path: Path, workspace: Path) -> list[_Entry]:
    """The entries of a record, or none when it cannot be read as one of this project."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if os.path.normcase(record["workspace"]) != os.path.normcase(str(workspace)):
            return []
        entries: list[_Entry] = []
        for raw, volume, index, directory in record["entries"]:
            entry = Path(raw)
            # A record never names anything but an entry inside its project.
            if (
                type(volume) is not int
                or type(directory) is not bool
                or not _inside(entry, workspace)
            ):
                return []
            entries.append((entry, (volume, bytes.fromhex(index)), directory))
        return entries
    except (OSError, ValueError, KeyError, TypeError):
        return []


def _encode_plan(workspace: Path, names: list[tuple[Path, bool]], at: float) -> bytes:
    return json.dumps(
        {
            "workspace": str(workspace),
            "at": at,
            "planned": [[str(path), directory] for path, directory in names],
        }
    ).encode("utf-8")


def _made_from_plan(file: Path, workspace: Path) -> list[_Entry]:
    """What an engine that was ended while it made the entries of a plan had made by then.

    The names were missing when the plan was written, and the engine makes them in one
    go. An entry with content, or one made later than that, is the person's.
    """
    try:
        plan = json.loads(file.read_text(encoding="utf-8"))
        if os.path.normcase(plan["workspace"]) != os.path.normcase(str(workspace)):
            return []
        planned = {Path(raw): directory for raw, directory in plan["planned"]}
        last = float(plan["at"])
    except (OSError, ValueError, KeyError, TypeError):
        return []
    if any(not _inside(path, workspace) for path in planned):
        return []
    empty: dict[Path, float] = {}
    # Children first, so that a folder is judged by what else is in it.
    for path in sorted(planned, key=lambda path: len(path.parts), reverse=True):
        info = _empty_entry(path, tuple(child for child in empty if child.parent == path))
        if info is not None and stat.S_ISDIR(info.st_mode) == planned[path]:
            # Not when it was created: Windows gives a name that was used moments ago
            # the time of the earlier entry.
            empty[path] = info.st_mtime
    from ._windows_git_reservations import identify

    entries: list[_Entry] = []
    for path, made in sorted(empty.items(), key=lambda item: item[1]):
        if abs(made - last) > _MADE_TOGETHER_S:
            continue
        last = max(last, made)
        entry = identify(path)
        if entry is not None:
            entries.append(entry)
    return entries


def by_project(workspaces: list[Path], entries: list[_Named]) -> dict[Path, list[_Named]]:
    """Each entry under the project it was made in: the innermost one that contains it.

    One command can have a project and a folder inside it as two projects.
    An entry of the inner one belongs in the inner one's record only, where
    every command that relies on it looks.
    """
    result: dict[Path, list[_Named]] = {workspace: [] for workspace in workspaces}
    for entry in entries:
        inside = [workspace for workspace in workspaces if entry[0].is_relative_to(workspace)]
        if inside:
            result[max(inside, key=lambda workspace: len(workspace.parts))].append(entry)
    return result


def recorded_files(workspace: Path) -> list[Path]:
    """The reserved files of ``workspace`` that are on record and still empty.

    For a reader that must not take them for the person's files, such as Git
    adding everything. A file that was written to since is the person's.
    """
    try:
        files = list(records_folder(workspace).iterdir())
    except (OSError, ConfigError):
        return []
    found: list[Path] = []
    for file in files:
        if file.suffix not in {".json", ".ended"}:
            continue
        for path, _, directory in _decode(file, workspace):
            try:
                if not directory and path not in found and path.stat().st_size == 0:
                    found.append(path)
            except OSError:
                continue
    return found


def _added_to_git(workspace: Path, files: list[Path]) -> set[Path]:
    """The files among ``files`` that Git has staged or tracks as the empty files they are.

    The person's Git works while a command runs, and "git add ." takes the
    empty reserved files along. From then on they are the person's: removing
    one would show up as a deletion in the repository. The repository may lie
    above the folder, as in a repository of several projects. An entry with
    content is something else: a tracked file that was deleted, whose name
    the reservation then took.
    """
    if not files:
        return set()
    try:
        from dulwich.repo import Repo

        repository = Repo.discover(str(workspace))
        try:
            top = Path(repository.path).resolve()
            index = repository.open_index()
            added = set()
            for file in files:
                try:
                    name = file.resolve().relative_to(top).as_posix().encode("utf-8")
                    if name in index and getattr(index[name], "size", 0) == 0:
                        added.add(file)
                except (ValueError, OSError, KeyError):
                    continue  # one file that cannot be judged does not decide the others
            return added
        finally:
            repository.close()
    except Exception:  # noqa: BLE001 - no repository here, or one that cannot be read
        return set()


def remove_unheld_reservations(workspace: Path) -> list[Path]:
    """Remove the recorded entries of ``workspace`` once no background command there runs.

    The caller holds the project's lease. Returns the paths that were removed.
    A record that is still held open means a command still relies on the
    entries: nothing is removed, and the records of the commands that have
    ended wait, renamed, for the last one.
    """
    try:
        folder = records_folder(workspace)
        files = sorted(folder.iterdir())
    except (OSError, ConfigError):
        return []
    ended: list[Path] = []
    running = False
    for file in files:
        if file.suffix == ".json":
            waiting = file.with_suffix(".ended")
            try:
                os.replace(file, waiting)
            except OSError:
                running = True
                continue
            file = waiting
        if file.suffix == ".ended":
            ended.append(file)
    if running:
        return []
    entries: list[_Entry] = []
    for file in ended:
        for entry in (*_decode(file, workspace), *_made_from_plan(file, workspace)):
            if entry not in entries:
                entries.append(entry)
    removed: list[Path] = []
    busy: list[_Entry] = []
    theirs = _added_to_git(workspace, [path for path, _, directory in entries if not directory])
    entries = [entry for entry in entries if entry[0] not in theirs]
    if entries:
        from ._windows_git_reservations import remove_reservations

        # Parents first, as they were made; removal takes them in reverse.
        entries.sort(key=lambda entry: len(entry[0].parts))
        removed, busy = remove_reservations(entries, announce=True)
    if busy:
        # Something still has an entry open, a process of the stopped command
        # on its way out for one. What is left is tried again by the next
        # command in the project.
        try:
            (folder / (secrets.token_hex(8) + ".ended")).write_bytes(
                _encode(workspace, sorted(busy, key=lambda entry: len(entry[0].parts)))
            )
        except OSError:
            return removed  # keep the records as they are
    for file in ended:
        try:
            file.unlink()
        except OSError:
            pass
    try:
        folder.rmdir()
    except OSError:
        pass
    return removed


def background_command_runs(workspace: Path) -> bool:
    """Whether a command still holds its record. Asked right after ``remove_unheld_reservations``,
    which renames the records nobody holds."""
    try:
        return any(file.suffix == ".json" for file in records_folder(workspace).iterdir())
    except (OSError, ConfigError):
        return False


def take_back_after_ended_engines(pauses_s: tuple[float, ...] = (5.0, 30.0)) -> None:
    """Take back what commands of engines that are gone left, in every project on record.

    For the start of an engine: the app starts one after it ended another, and the
    person may never run a command in that project again. The processes of the ended
    engine can hold an entry for a moment longer, so what is left is tried again.
    """
    for pause in (*pauses_s, None):
        if not _take_back_in_every_project() or pause is None:
            return
        time.sleep(pause)


def _take_back_in_every_project() -> bool:
    """One round. Whether a project still has a record."""
    from ._windows_git_reservations import GitLease

    left = False
    try:
        folders = list(records_folder(Path()).parent.iterdir())
    except (OSError, ConfigError):
        return False
    for folder in folders:
        try:
            workspace = next(
                Path(json.loads(file.read_text(encoding="utf-8"))["workspace"])
                for file in folder.iterdir()
                if file.suffix in {".json", ".ended"}
            )
            if records_folder(workspace) != folder:
                continue
            # Busy means that a command runs there, which does the same when it ends.
            lease = GitLease(workspace, 0, None)
        except TimeoutError:
            left = True
            continue
        except (StopIteration, OSError, ValueError, KeyError, TypeError):
            continue
        try:
            remove_unheld_reservations(workspace)
        except Exception:  # noqa: BLE001 - one project never keeps the others from their turn
            pass
        finally:
            lease.close()
        left = left or _on_record(workspace)
    return left


# Folders only Alysis uses. Nobody makes all of them by hand and leaves them empty.
_ONLY_ALYSIS = (".alysis", ".sylliptor", ".alysis_skills")


def _empty_entry(path: Path, inside: tuple[Path, ...] = ()) -> os.stat_result | None:
    """What ``path`` is, or ``None`` when it has content other than ``inside`` or is a link."""
    try:
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode) and not path.is_junction():
            empty = set(path.iterdir()) <= set(inside)
        else:
            empty = stat.S_ISREG(info.st_mode) and info.st_size == 0 and info.st_nlink == 1
    except OSError:
        return None
    return info if empty else None


def unrecorded_leftovers(workspace: Path, names: list[tuple[str, ...]]) -> list[Path]:
    """Reservations of an engine that kept no records yet, parents first.

    Their names alone prove nothing: a ``.git`` or a ``CLAUDE.md`` is usually the
    person's. They count only when they are empty and when the folders only Alysis
    uses were left there empty in the same few seconds.
    """

    def untouched_since(path: Path, inside: tuple[Path, ...] = ()) -> float | None:
        """When an entry without content was made, or ``None`` when it is anything else."""
        info = _empty_entry(path, inside)
        if info is None:
            return None
        # Making our own entry in the person's folder changes when that folder was last
        # changed, not when it was made.
        return getattr(info, "st_birthtime", info.st_mtime) if inside else info.st_mtime

    marks = [untouched_since(workspace / name) for name in _ONLY_ALYSIS]
    if None in marks or max(marks) - min(marks) > _MADE_TOGETHER_S:
        return []
    found: list[Path] = []
    # Longest first, so that a folder is judged by what else is in it.
    entries = {parts[:end] for parts in names for end in range(1, len(parts) + 1)}
    for parts in sorted(entries, key=len, reverse=True):
        path = workspace.joinpath(*parts)
        made = untouched_since(path, tuple(child for child in found if child.parent == path))
        if made is not None and all(abs(made - mark) <= _MADE_TOGETHER_S for mark in marks):
            found.append(path)
    return found[::-1]


_looked_for_leftovers: set[Path] = set()


def remove_unrecorded_leftovers(workspace: Path) -> list[Path]:
    """Once per engine and project. The caller holds the project's lease."""
    if workspace in _looked_for_leftovers:
        return []
    _looked_for_leftovers.add(workspace)
    from .windows_sandbox import protected_project_names

    found = unrecorded_leftovers(workspace, protected_project_names())
    if not found or _on_record(workspace):
        return []
    theirs = _added_to_git(workspace, [path for path in found if path.is_file()])
    from ._windows_git_reservations import identify, remove_reservations

    entries = [identify(path) for path in found if path not in theirs]
    # A program that still relies on one holds it, and Windows then refuses.
    return remove_reservations([entry for entry in entries if entry], announce=True)[0]


def _on_record(workspace: Path) -> bool:
    try:
        return any(records_folder(workspace).iterdir())
    except (OSError, ConfigError):
        return False
