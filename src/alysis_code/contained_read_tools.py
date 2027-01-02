"""Run workspace readers and approved mutations within the OS sandbox."""

from __future__ import annotations

import base64
import contextvars
import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import asdict, replace
from itertools import takewhile
from pathlib import Path
from typing import Any

from . import committed_edits
from .config import ConfigError
from .diff_paths import iter_patch_paths
from .engine_program import engine_program
from .host_read_worker import (
    FILESYSTEM_ONLY_TOOLS,
    MAX_REQUEST_BYTES,
    MAX_RESULT_BYTES,
    READ_TOOLS,
    READS_GIT_ITSELF,
    REPOSITORY_TOOLS,
    WRITE_TOOLS,
)
from .host_tool_packet import stage_packet
from .interrupted_writes import (
    SETTLE_TOOL,
    TouchedFile,
    left_behind,
    left_names,
    operation_of_packet,
    outcome,
    touched_files,
)
from .linux_containment import held_by_running_commands
from .macos_access import FileIdentity
from .patient_wait import FILE_WORK, patiently
from .process_reaping import CommandCancelledError, CommandCleanupError
from .project_folders import allowed_roots
from .sandbox_bookkeeping import kept_from_a_running_command
from .sandbox_runner import (
    bubblewrap_is_refused,
    build_shell_runner_from_settings,
    host_name,
    select_shell_sandbox_backend,
)
from .sandbox_settings import ShellSandboxSettings, host_sandbox_holds_engine
from .skills.conventions import is_instruction_file
from .unfinished_changes import ChangeNote, has_notes, left_by_ended_engines, note_change


class ContainedGitDirectoryError(ConfigError):
    """The fixed read worker reported an explicit native Git directory denial."""


class _WorkerEnded(ConfigError):
    """The worker ended without an answer, so it may have stopped half-way.

    ``launch`` is the sandbox's own reason when the worker never started (_launch_failure).
    """

    def __init__(self, launch: str = "") -> None:
        super().__init__(f"Contained read worker failed; no host fallback was used{launch}")
        self.launch = launch


def _said_of(left: dict[str, list[str]]) -> str:
    """The names that ``interrupted_writes.settle`` had to leave, for the model to pass on."""
    said = ""
    if left["kept"]:
        said += (
            " Someone else has written the file since. That stays, and the version from before "
            f"this step is kept beside it as {', '.join(left['kept'])}."
        )
    if left["waiting"]:
        said += (
            " It could not be put back yet, perhaps because another program uses it. Its "
            f"content from before is in {', '.join(left['waiting'])}; Alysis tries again when "
            "it is next started in this folder."
        )
    if left["altered"]:
        said += (
            f" {', '.join(left['altered'])} no longer holds what was there before this step: "
            "another program changed it. So it was not put back. Look at it before using it."
        )
    return said


def _why_stopped(failure: BaseException) -> str:
    if isinstance(failure, TimeoutError):
        return "another command was still working in this folder"
    if isinstance(failure, subprocess.TimeoutExpired):
        why = getattr(failure, "why", None)
        return why or f"it took longer than {failure.timeout:g} seconds"
    if launch := getattr(failure, "launch", ""):
        return f"its program could not start and no host fallback was used{launch}"
    return "its program ended without an answer"


def _worker_argv() -> list[str]:
    return engine_program("alysis_code.host_read_worker", "--alysis-internal-file-worker")


def _launch_failure(completed: Any) -> str:
    """Bubblewrap's own reason that the worker never started, or "". Nothing else the command
    printed is repeated: a worker that ran can name private files in its errors."""
    lines = [line.strip() for line in str(completed.stderr or "").splitlines()]
    reason = next((line for line in lines if line.startswith("bwrap: ")), "")
    return f" ({reason[:200]})" if reason else ""


def _patch_takes_files_away(arguments: dict[str, Any]) -> bool:
    patch = str(arguments.get("patch") or "")
    return (
        re.search(r"^(\+\+\+ /dev/null|deleted file mode|rename from) ?", patch, re.M) is not None
    )


def _changed_paths(name: str, arguments: dict[str, Any]) -> tuple[str, ...]:
    """Every path a mutation names as one it changes (host_read_worker.WRITE_TOOLS)."""
    fields = ("path", "destination_path", *(() if name == "fs_copy" else ("source_path",)))
    named = [arguments.get(field) for field in fields]
    if name == "git_apply_patch":
        named.extend(iter_patch_paths(str(arguments.get("patch") or "")))
    if name == SETTLE_TOOL:
        named.extend(file["path"] for file in arguments["files"])
    return tuple(str(path) for path in named if path is not None)


class ContainedReadTools:
    def __init__(
        self,
        settings: ShellSandboxSettings,
        root: Path,
        *,
        opaque_files: tuple[FileIdentity, ...] = (),
    ):
        self.root = root
        self.opaque_files = opaque_files
        self.write_allowed = settings.filesystem_access == "workspace-write"
        self.settings = replace(
            settings,
            mode="strict",
            filesystem_access="read-only",
            network="off",
            network_domains=None,
            private_network_endpoints=(),
            additional_read_files=(),
            unix_sockets=(),
            forward_env=(),
            ssh_agent_socket=None,
            git_metadata_access=False,
            github_auth=False,
            preview_access="auto",
            clear_env=True,
            protect_repo_meta=True,
            safe_git_writes=False,
            unavailable_fallback="refuse",
            windows_directory_discovery=False,
            windows_read_roots=tuple(
                dict.fromkeys(
                    (
                        *settings.windows_read_roots,
                        *[
                            str(Path(p).resolve())
                            for p in (
                                sys.prefix,
                                sys.exec_prefix,
                                sys.base_prefix,
                                sys.base_exec_prefix,
                            )
                        ],
                        str(Path(__file__).parent.resolve()),
                    )
                )
            ),
        )
        self.runner = None
        self.write_runner = None
        # Captured with the settings: nothing later in this process's environment can add it.
        self.in_host_sandbox = host_sandbox_holds_engine()
        self._earlier_lock = threading.RLock()
        self._earlier_seen = False
        self._earlier_tried: set[str] = set()
        self._earlier_notices: list[str] = []

    @classmethod
    def for_settings(cls, settings: ShellSandboxSettings, root: Path) -> ContainedReadTools | None:
        if settings.mode == "off":
            return None
        # Resolve lazily at first use. Unsupported strict configurations must
        # refuse the read, never silently return to an unsandboxed host reader.
        tools = cls(settings, root)
        tools.finish_earlier_changes_soon()
        return tools

    def finish_earlier_changes_soon(self) -> None:
        """Do ``finish_earlier_changes`` beside whatever comes next; a file step waits for it."""
        if not self.write_allowed or self.opaque_files or not has_notes(self.root):
            return
        threading.Thread(
            target=contextvars.copy_context().run,
            args=(self.finish_earlier_changes,),
            name="alysis-earlier-changes",
            daemon=True,
        ).start()

    def finish_earlier_changes(self, *, again: bool = False) -> None:
        """Tidy up what an engine that was ended during a file change left in this folder.

        The person's file may be waiting under another name, so this comes before the
        folder is read. Each leftover is tried once here; what can't be tidied up now is
        left to a later engine.
        """
        if not self.write_allowed or self.opaque_files:
            return
        with self._earlier_lock:
            if self._earlier_seen and not again:
                return
            self._earlier_seen = True
            for note in left_by_ended_engines(self.root):
                if note.operation in self._earlier_tried:
                    note.let_go()
                    continue
                self._earlier_tried.add(note.operation)
                try:
                    if left_behind(self.root, note.operation, note.files):
                        left = self._settle_files(note.operation, note.tool, note.files)
                        if said := _said_of(left):
                            names = ", ".join(file.path for file in note.files)
                            self._earlier_notices.append(
                                f"Alysis was closed while it changed {names}.{said}"
                            )
                        if left["waiting"]:
                            note.let_go()
                            continue
                except Exception:  # noqa: BLE001 - never fails the step that comes next
                    note.let_go()
                else:
                    note.done()

    def with_earlier_notice(self, result: dict[str, Any]) -> dict[str, Any]:
        """Say once, with the next result, what became of files an ended engine was changing."""
        with self._earlier_lock:
            notices, self._earlier_notices = self._earlier_notices, []
        return {**result, "earlier_change": " ".join(notices)} if notices else result

    def _settle_files(
        self, operation: str, tool: str, files: list[TouchedFile]
    ) -> dict[str, list[str]]:
        folders = allowed_roots(self.root)
        return self.run_write(
            SETTLE_TOOL,
            {
                "operation": operation,
                "tool": tool,
                "files": [asdict(file) for file in files],
                "instructions": [
                    file.path
                    for file in files
                    if is_instruction_file(folders[0] / file.path, folders=folders)
                ],
            },
        )

    def run(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        cancel_check: Callable[[], bool] | None = None,
        timeout_s: int = FILE_WORK.longest_s,
    ) -> dict[str, Any]:
        if name not in READ_TOOLS:
            raise ConfigError("This tool cannot run in the contained read worker")
        self.finish_earlier_changes()
        raw = self._request(name, arguments)
        if len(raw) > MAX_REQUEST_BYTES:
            raise ConfigError("Contained read request is too large; narrow the request")
        encoded = base64.b64encode(raw).decode("ascii")
        try:
            result = self._invoke(
                [encoded], tool=name, write=False, cancel_check=cancel_check, timeout_s=timeout_s
            )
            return self.with_earlier_notice(result)
        except (subprocess.TimeoutExpired, TimeoutError) as exc:
            raise ConfigError(
                f"{name} did not finish: {_why_stopped(exc)}. Try again, or ask for less at once."
            ) from exc

    def run_write(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        cancel_check: Callable[[], bool] | None = None,
        timeout_s: int = FILE_WORK.longest_s,
    ) -> dict[str, Any]:
        if not self.write_allowed:
            raise ConfigError("Contained mutations are disabled by the read-only filesystem policy")
        if name not in WRITE_TOOLS:
            raise ConfigError("This tool cannot run in the contained mutation worker")
        if name != SETTLE_TOOL:
            self.finish_earlier_changes(again=True)
        expected = committed_edits.expected_worker_edit(self.root, name, arguments)
        in_place = self._keeps_the_file_of_a_running_command(name, arguments)
        raw = self._request(name, {**arguments, "in_place": True} if in_place else arguments)
        files = [] if name == SETTLE_TOOL else touched_files(name, arguments)
        note = None
        try:
            with stage_packet(self.root, raw) as packet:
                # Use cwd-relative names: bubblewrap's primary root is /workspace.
                args = ["--request-file", packet.name, hashlib.sha256(raw).hexdigest()]
                operation = operation_of_packet(packet.name)
                if operation is not None:
                    try:
                        note = note_change(self.root, operation, name, files)
                    except OSError:
                        pass  # the change is made without one
                try:
                    result = self._invoke(
                        args,
                        tool=name,
                        write=True,
                        cancel_check=cancel_check,
                        timeout_s=timeout_s,
                        expected_edit=expected,
                        changes=_changed_paths(name, arguments),
                    )
                    return result if name == SETTLE_TOOL else self.with_earlier_notice(result)
                except (
                    _WorkerEnded,
                    subprocess.TimeoutExpired,
                    TimeoutError,
                    CommandCancelledError,
                    CommandCleanupError,
                ) as exc:
                    failure = exc
            if name == SETTLE_TOOL:
                raise failure
            state = self._settle(name, arguments, files, operation, failure)
        finally:
            if note is not None:
                self._close_note(note)
        if isinstance(failure, CommandCancelledError):
            failure.add_note(state)
            raise failure
        raise ConfigError(f"{name} did not finish: {_why_stopped(failure)}. {state}") from failure

    def _keeps_the_file_of_a_running_command(self, name: str, arguments: dict[str, Any]) -> bool:
        """Whether this change must go into the same file, for a command not to get it.

        A running command is kept from AGENTS.md and the like by a hold on the file that was
        there. A new text can be written into it; any other change would end the hold.
        """
        if not sys.platform.startswith("linux") or name in {"fs_mkdir", SETTLE_TOOL}:
            return False
        if select_shell_sandbox_backend(self.settings).backend != "bwrap":
            return False
        changed = {(self.root / path).resolve(): path for path in _changed_paths(name, arguments)}
        if name == "git_apply_patch" and _patch_takes_files_away(arguments):
            # Git also removes the folders this leaves empty, up to the project itself.
            roots = allowed_roots(self.root)
            for path in list(changed):
                below = takewhile(lambda folder: folder not in roots, path.parents)
                changed.update((folder, str(folder)) for folder in below)
        held = held_by_running_commands(changed)
        if not held:
            return False
        if name in {"fs_write_prepared", "fs_edit_prepared"} and all(map(Path.is_file, held)):
            return True
        raise ConfigError(kept_from_a_running_command(sorted(changed[path] for path in held)))

    def _close_note(self, note: ChangeNote) -> None:
        try:
            if left_behind(self.root, note.operation, note.files):
                # Its program may still be running. Only a later engine tries again.
                self._earlier_tried.add(note.operation)
                note.let_go()
            else:
                note.done()
        except OSError:
            note.let_go()

    def _settle(
        self,
        name: str,
        arguments: dict[str, Any],
        files: list[TouchedFile],
        operation: str | None,
        failure: Exception,
    ) -> str:
        """Tidy up after a change that was stopped, and say what is true of its files now."""
        if isinstance(failure, CommandCleanupError) or getattr(failure, "cleanup_pending", False):
            names = ", ".join(file.path for file in files) or str(arguments.get("path", ""))
            return (
                f"It could not be confirmed that its program has ended, so {names} may still "
                "change. Read the result before going on."
            )
        if name == "fs_mkdir":
            made = (self.root / str(arguments.get("path", ""))).is_dir()
            return "The folder is there." if made else "The folder was not made; try again."
        if not files:
            return "Look at the folder before going on."
        left: dict[str, list[str]] = {"kept": [], "waiting": [], "altered": []}
        if operation is not None and left_behind(self.root, operation, files):
            # The person's file may be waiting under another name. This runs to its
            # end also when the change itself was stopped by the person.
            try:
                left = self._settle_files(operation, name, files)
            except Exception as exc:  # noqa: BLE001 - reported below, with what is left
                names = ", ".join(left_names(self.root, operation, files))
                return (
                    f"{outcome(self.root, files)} Cleaning up failed as well ({exc}); these "
                    f"copies made by this step are still there: {names}."
                )
        return f"{outcome(self.root, files)}{_said_of(left)}"

    def _request(self, name: str, arguments: dict[str, Any]) -> bytes:
        request: dict[str, Any] = {"tool": name, "arguments": arguments}
        if self.opaque_files:
            if name != "fs_read":
                raise ConfigError("Opaque authentication evidence only permits file inspection")
            request["opaque_files"] = [asdict(identity) for identity in self.opaque_files]
        folders = [str(path) for path in allowed_roots(self.root)[1:]]
        if folders:
            request["project_folders"] = folders
        if READS_GIT_ITSELF and name in REPOSITORY_TOOLS:
            from .git_native import line_end_settings

            # Read out here: the worker reaches none of the files the person's Git goes by.
            request["git_settings"] = line_end_settings()
        return json.dumps(request, ensure_ascii=True).encode()

    def _invoke(
        self,
        arguments: list[str],
        *,
        tool: str,
        write: bool,
        cancel_check,
        timeout_s: int,
        expected_edit: dict[str, Any] | None = None,
        changes: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        choice = select_shell_sandbox_backend(self.settings)
        if choice.backend not in {"windows-mxc", "windows-native", "bwrap", "seatbelt"}:
            raise ConfigError(
                "No qualified contained file worker is available; no host fallback was used"
            )
        if write:
            if self.write_runner is None:
                self.write_runner = build_shell_runner_from_settings(
                    replace(self.settings, filesystem_access="workspace-write"), self.root
                )
            runner = self.write_runner
        else:
            if self.runner is None:
                self.runner = build_shell_runner_from_settings(self.settings, self.root)
            runner = self.runner
        budget = max(1, min(timeout_s, FILE_WORK.longest_s))
        # A caller that allows less time than a quiet step may take keeps its limit.
        patience = FILE_WORK if budget > FILE_WORK.quiet_s else None
        cancel_check = cancel_check or (lambda: False)
        renamed = False
        if choice.backend == "windows-mxc":
            run_worker = getattr(runner, "run_file_worker", None)
            if run_worker is None:
                raise ConfigError("The selected sandbox cannot directly launch the file worker.")
            with patiently(patience):
                completed = run_worker(
                    root=self.root,
                    arguments=arguments,
                    tool=tool,
                    changes=changes,
                    timeout_s=budget,
                    cancel_check=cancel_check,
                )
        elif (
            choice.backend == "bwrap"
            and self.in_host_sandbox
            and bubblewrap_is_refused(shutil.which("bwrap") or "bwrap")
        ):
            if tool in REPOSITORY_TOOLS:
                raise ConfigError(
                    "Git repositories can't be read here: no sandbox can keep Git to this folder. "
                    "Read, search and change the files themselves instead."
                )
            with patiently(patience):
                completed = runner.run_in_host_sandbox(
                    root=self.root,
                    argv=[*_worker_argv(), *arguments],
                    changes=changes,
                    timeout_s=budget,
                    cancel_check=cancel_check,
                )
        else:
            argv = [*_worker_argv(), *arguments]
            renamed = choice.backend == "bwrap"
            if choice.backend == "windows-native":
                from .windows_sandbox import powershell_literal

                command = "& " + " ".join("'" + powershell_literal(item) + "'" for item in argv)
                command += "; exit $LASTEXITCODE"
            else:
                command = shlex.join(argv)
            with patiently(patience):
                completed = runner.run(
                    root=self.root,
                    cwd=self.root,
                    cmd=command,
                    timeout_s=budget,
                    cancel_check=cancel_check,
                    **(
                        {
                            "system_path_only": tool in FILESYSTEM_ONLY_TOOLS,
                            "file_tool": write,
                        }
                        if choice.backend == "bwrap"
                        else {}
                    ),
                )
        if len(completed.stdout) > MAX_RESULT_BYTES + 256:
            raise ConfigError("Contained read returned an oversized result")
        try:
            envelope = json.loads(completed.stdout)
        except (TypeError, ValueError) as exc:
            raise _WorkerEnded(_launch_failure(completed)) from exc
        if (
            completed.returncode != 0
            or not isinstance(envelope, dict)
            or envelope.get("ok") is not True
            or not isinstance(envelope.get("result"), dict)
        ):
            # The tool's own answer, such as a file that isn't there: no refusal of the sandbox.
            detail = envelope.get("error") if isinstance(envelope, dict) else None
            detail = detail or "The sandbox gave no valid answer to this file step."
            if isinstance(envelope, dict) and isinstance(envelope.get("stale_path"), str):
                from .tools.fs import StaleFileError

                raise StaleFileError(envelope["stale_path"])
            if (
                not write
                and choice.backend == "windows-mxc"
                and completed.returncode == 1
                and isinstance(envelope, dict)
                and envelope.get("ok") is False
                and isinstance(envelope.get("error"), str)
                and envelope.get("error_code") == "git_directory_access_denied"
            ):
                raise ContainedGitDirectoryError(str(detail)[:2000])
            raise ConfigError(str(detail)[:2000])
        if expected_edit is not None:
            committed_edits.relay_worker(self.root, expected_edit, envelope.get("committed_edit"))
        result = envelope["result"]
        if renamed and isinstance(listed := result.get("root"), str):
            # The project has another name in there, which opens nothing for the person.
            result["root"] = str(host_name(listed, self.root))
        return result
