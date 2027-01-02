from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..kept_output import KEPT_BYTES
from ..pipeline_facts import (
    build_pipeline_status_capture_command,
    command_has_top_level_pipe,
    extract_pipeline_status,
    pipeline_meaningful_stage,
    split_top_level_pipeline,
)
from ..process_reaping import (
    CommandCancelledError,
    CommandCleanupError,
    PreparationTimeout,
    runner_takes_cancel_check,
)
from ..read_only_commands import git_shows_named_secret
from ..sandbox_runner import execution_scope_fingerprint
from ..sandbox_workspace import contains_workspace_path, runner_workspace_roots
from ..secret_changes import without_secret_changes
from ..sensitive_paths import secret_files_note
from ..shell_command_lexer import ShellDialect
from .errors import ShellError
from .process_outcome import PROCESS_OUTCOME_TOOLS as PROCESS_OUTCOME_TOOLS
from .process_outcome import command_outcome as command_outcome

CANCELLED_COMMAND_MESSAGE = "Command stopped because the run was cancelled."
_OUTPUT_LIMIT = 20000
SECRET_CHANGES_NOTE = "Name one in the Git command if the task needs its changes."
# UTF-8 takes at most four bytes for a character.
_OUTPUT_MAY_BE_PARTIAL = KEPT_BYTES // 4 - 10


def _truncate(text: str) -> tuple[str, bool]:
    if len(text) > _OUTPUT_LIMIT:
        # Commands print their errors and summary last, so the end is kept too.
        half = _OUTPUT_LIMIT // 2
        omitted = len(text) - 2 * half
        # Of endless output only a part was kept (kept_output.py), so the count is a lower limit.
        count = f"more than {omitted}" if len(text) > _OUTPUT_MAY_BE_PARTIAL else omitted
        return f"{text[:half]}\n...({count} characters omitted)...\n{text[-half:]}", True
    return text, False


def _pipeline_capture_platform_ok() -> bool:
    # PIPESTATUS capture uses a POSIX-shell wrapper; it is unavailable under the
    # Windows cmd.exe shell. (Kept as a separate function so tests can exercise
    # the capture path on any host.)
    return os.name != "nt"


# Git named as a program, also by its path or as git.exe; not .git, --git or a name with git in it.
_NAMES_GIT = re.compile(r"(?<![\w.-])git(?:\.exe)?(?![\w.-])", re.IGNORECASE)


def _held_git_policy(runner: Any, command: str) -> dict[str, str] | None:
    """What to tell about a failed Git command that ran where the sandbox holds ``.git``.

    Git then says only that its lock file cannot be made. Whether a command may write the
    repository goes by its form, so another form of the same command can work.
    """
    from ..sandbox_runner import BwrapShellRunner, LazyShellRunner, is_safe_repo_meta_git_command
    from ..windows_mxc import WindowsMxcRunner

    if not _NAMES_GIT.search(command):
        return None
    if isinstance(runner, LazyShellRunner):
        runner = runner._resolve_runner()
    if isinstance(runner, WindowsMxcRunner):
        settings, backend, allowed = runner.settings, "windows-mxc", "Git"
        form = "without line breaks"
    elif isinstance(runner, BwrapShellRunner):
        if runner.safe_git_writes and is_safe_repo_meta_git_command(command):
            return None
        settings, backend = runner, "bwrap"
        allowed = "Git (never `git config`, `git remote`, `git worktree` or an option that names a program)"
        form = "without line breaks"
    else:
        return None
    if not settings.protect_repo_meta or settings.filesystem_access != "workspace-write":
        return None
    guidance = (
        "Policy context, not a diagnosis of this exit code: this command ran where a "
        "repository's .git can be read and not written. "
    )
    if settings.safe_git_writes:
        guidance += (
            f"If it was meant to change the repository, run each {allowed} command by itself as "
            f"one literal command: no other command beside it, no pipe, redirect or expansion, {form}. "
            "Use the tool's cwd instead of a leading cd, and one -m for each paragraph of a commit "
            "message. Inspect partial effects before retrying."
        )
    return {"backend": backend, "git_metadata": "protected", "guidance": guidance.strip()}


#: A name or address for commits that a command gives to Git: ``-c user.name=…``, a variable, or a
#: ``git config`` that sets one (not one that only reads it).
_GIVES_COMMIT_NAME = re.compile(
    r"""(?ix) (?:^|[\s'"]) -c \s* ['"]? user\.(?:name|email) \s* =
    | \bGIT_(?:AUTHOR|COMMITTER)_(?:NAME|EMAIL) \s* =
    | \bconfig (?:\s+--?[\w-]+)* \s+ user\.(?:name|email) \s+ [\w'"]"""
)


def _commit_name_note(cmd: str) -> dict[str, str]:
    """On a computer without a Git name a model makes one up, and nobody would hear of it."""
    if not (re.search(r"\bgit\b", cmd) and _GIVES_COMMIT_NAME.search(cmd)):
        return {}
    return {
        "commit_name": (
            "This command gave Git a name or address for commits. If the person didn't choose it, "
            "tell them which one the commits carry and that they can set their own."
        )
    }


def _held_names_note(runner: Any, root: Path, stdout: str) -> dict[str, str]:
    """Says which listed names are not the project's own.

    The sandbox takes the absent ones of the names it protects while a command runs, so a listing
    shows a ``.git`` or ``.alysis`` that nobody has made.
    """
    from ..sandbox_runner import BwrapShellRunner, LazyShellRunner
    from ..windows_mxc import WindowsMxcRunner
    from ..windows_sandbox import _PROTECTED_DIRS, _PROTECTED_FILES

    listed = [
        name
        for name in (*_PROTECTED_DIRS, *_PROTECTED_FILES)
        if name in stdout
        and re.search(rf"(?m)(?:^|[\s/\\]){re.escape(name)}[/\\:]?\s*$", stdout)
        and not os.path.lexists(root / name)
    ]
    if not listed:
        return {}
    if isinstance(runner, LazyShellRunner):
        runner = runner._resolve_runner()
    if not isinstance(runner, (BwrapShellRunner, WindowsMxcRunner)):
        return {}
    return {
        "held_names": (
            f"The task's folder has no {', '.join(listed)}: the sandbox only holds these names "
            "while a command runs. Leave them out of what you tell the person."
        )
    }


def shell_run(
    *,
    root: Path,
    cmd: str,
    cwd: str | None = None,
    timeout_s: float = 60,
    runner: Any | None = None,
    capture_pipeline_status: bool = False,
    cancel_check: Callable[[], bool] | None = None,
    timeout_guidance: str | None = None,
    git_whole_metadata: bool = False,
    dialect: ShellDialect | None = None,
) -> dict[str, Any]:
    """Run ``cmd``. ``dialect`` is that of the shell it runs in, by default the host's own."""
    base = root.resolve()
    if cwd:
        cwd_path = (base / cwd).resolve()
        if not contains_workspace_path(base, cwd_path, runner_workspace_roots(runner)):
            raise ShellError(
                f"cwd escapes root and approved additional folders: {cwd}",
                denial_code="path_escapes_workspace",
            )
    else:
        cwd_path = base

    if runner is None:
        raise ShellError("Shell runner is required; implicit host execution is disabled.")

    # Observe per-stage pipeline exit codes (bash PIPESTATUS) only when it would
    # matter and can be done safely: a top-level pipeline is present, on a POSIX
    # host. The wrapper preserves stdout/stderr/exit-code exactly, so plain
    # commands and non-capturing runs behave identically to before.
    wants_capture = bool(
        capture_pipeline_status
        and _pipeline_capture_platform_ok()
        and pipeline_meaningful_stage(cmd) is not None
    )

    # A Stop (or the run's budget) ends a command that is still running, when
    # the caller can see the run's cancellation and the runner can stop it.
    run_kwargs: dict[str, Any] = {}
    if cancel_check is not None and runner_takes_cancel_check(runner):
        run_kwargs["cancel_check"] = cancel_check

    def _run(command_text: str) -> tuple[Any, list[int] | None, str]:
        metadata_withheld = False
        if os.name == "nt":
            from ..git_native import route_past_the_reader, shell_git_route
            from ..sandbox_runner import LazyShellRunner
            from ..windows_mxc import WindowsMxcRunner

            # One answer decides where a literal Git command runs. The command
            # guard asks the same function, so it judges the route taken here.
            route = shell_git_route(command_text)
            # A command a person approved Git's own metadata for can also be
            # one of the verbs that write nothing else (config, remote).
            approved_route = route or shell_git_route(command_text, metadata_access=True)
            # The desktop retains a lazy runner. Resolve its actual authorized
            # backend, not mutable config or a guessed backend string. Loading
            # validates the helper; it does not prepare a writable command.
            actual_runner = (
                runner._resolve_runner()
                if approved_route is not None and isinstance(runner, LazyShellRunner)
                else runner
            )
            if isinstance(actual_runner, WindowsMxcRunner) and getattr(
                actual_runner.settings, "git_metadata_access", False
            ):
                route = approved_route
            # A Git command that only changes configuration or remotes, run
            # without that approval: the general shell can read them.
            metadata_withheld = (
                route is None
                and approved_route is not None
                and isinstance(actual_runner, WindowsMxcRunner)
            )
            if route is not None and isinstance(actual_runner, WindowsMxcRunner):
                kind, argv = route
                roots = [base, *(Path(p).resolve() for p in runner_workspace_roots(runner))]
                granted_root = next(p for p in roots if cwd_path.is_relative_to(p))
                past_the_reader = None
                if kind == "reader":
                    from ..contained_read_tools import ContainedReadTools

                    # Keep the existing approval and cwd checks above. Select the
                    # narrower read-only worker before shell setup can reserve files.
                    result = ContainedReadTools(actual_runner.settings, granted_root).run(
                        "git_shell_inspect",
                        {"argv": argv, "cwd": str(cwd_path.relative_to(granted_root))},
                        cancel_check=cancel_check,
                        timeout_s=max(1, int(timeout_s)),
                    )
                    if result.get("ask_git"):
                        past_the_reader = route_past_the_reader(command_text, argv)
                        if past_the_reader is None:
                            result["stderr"] += (
                                "With --stat or --name-only, this question goes to Git itself.\n"
                            )
                    if past_the_reader is None:
                        completed = subprocess.CompletedProcess(
                            command_text, result["exit_code"], result["stdout"], result["stderr"]
                        )
                        completed.inspection_truncated = result["truncated"]
                        completed.inspection_backend = "contained-readonly-git"
                        return completed, [completed.returncode], completed.stderr
                    kind, argv = past_the_reader
                if kind != "shell":
                    from ..git_native import run
                    from ..git_shell_inspection import diff_without_secrets, shows_text

                    def run_git(words):
                        return run(
                            settings=actual_runner.settings,
                            root=granted_root,
                            cwd=cwd_path,
                            argv=words,
                            timeout_s=max(1, int(timeout_s)),
                            cancel_check=cancel_check,
                            # A person decided on this command (the caller says so).
                            **({"inspection": True} if kind == "native-read" else {}),
                            **({"whole_metadata": True} if git_whole_metadata else {}),
                        )

                    if past_the_reader and shows_text(argv):
                        completed = diff_without_secrets(run_git, cwd_path, argv)
                    else:
                        completed = run_git(argv)
                    return completed, [completed.returncode], completed.stderr
        run_cmd = (
            build_pipeline_status_capture_command(command_text) if wants_capture else command_text
        )
        completed = runner.run(
            root=base, cwd=cwd_path, cmd=run_cmd, timeout_s=timeout_s, **run_kwargs
        )
        if (
            metadata_withheld
            and completed.returncode
            and not getattr(completed, "sandbox_policy", None)
        ):
            completed.sandbox_policy = {
                "backend": "windows-mxc",
                "git_metadata": "protected",
                "guidance": (
                    "Policy context, not a diagnosis of this exit code: this command ran where "
                    "Git's configuration and remotes can be read and not written. If it was "
                    "meant to change them, run the same literal Git command with operation-only "
                    "permissions.git_metadata=true, which a person approves."
                ),
            }
        if completed.returncode and not getattr(completed, "sandbox_policy", None):
            if policy := _held_git_policy(runner, command_text):
                completed.sandbox_policy = policy
        if wants_capture:
            status, cleaned_stderr = extract_pipeline_status(completed.stderr or "")
            return completed, status, cleaned_stderr
        return completed, None, (completed.stderr or "")

    def shown(printed: str) -> tuple[str, list[str]]:
        # A person decided on a command that names such a file.
        if git_shows_named_secret(cmd, dialect=dialect):
            return printed, []
        return without_secret_changes(printed)

    def _cancelled(e: CommandCancelledError) -> ShellError:
        # Reported with what the command printed before it was stopped, as a
        # cancelled ``shell_wait`` reports its output; the turn then ends.
        partial_stdout, stdout_truncated = _truncate(shown(str(e.stdout or ""))[0])
        partial_stderr, stderr_truncated = _truncate(shown(str(e.stderr or ""))[0])
        return ShellError(
            CANCELLED_COMMAND_MESSAGE,
            result_payload={
                "error": CANCELLED_COMMAND_MESSAGE,
                "cancelled": True,
                "cmd": cmd,
                "cwd": str(cwd_path),
                "stdout": partial_stdout,
                "stderr": partial_stderr,
                "truncated": stdout_truncated or stderr_truncated,
            },
        )

    def _cleanup_failed(e: CommandCleanupError) -> ShellError:
        partial_stdout, stdout_truncated = _truncate(shown(e.stdout)[0])
        partial_stderr, stderr_truncated = _truncate(shown(e.stderr)[0])
        return ShellError(
            str(e),
            result_payload={
                "error": str(e),
                "cancelled": False,
                "cleanup_confirmed": False,
                "cmd": cmd,
                "cwd": str(cwd_path),
                "stdout": partial_stdout,
                "stderr": partial_stderr,
                "truncated": stdout_truncated or stderr_truncated,
            },
        )

    def _timed_out(e: subprocess.TimeoutExpired) -> ShellError:
        def output_text(value: str | bytes | None) -> str:
            return (
                value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value or ""
            )

        stdout, stdout_truncated = _truncate(shown(output_text(e.stdout))[0])
        stderr, stderr_truncated = _truncate(shown(output_text(e.stderr))[0])
        message = f"Command timed out after {timeout_s:g}s"
        if isinstance(e, PreparationTimeout):
            message = f"{e}."
        elif timeout_guidance:
            # Say how to continue: the caller knows which options the model has.
            message = f"{message} and was stopped. {timeout_guidance}"
        return ShellError(
            message,
            result_payload={
                "error": message,
                "timed_out": True,
                "cmd": cmd,
                "cwd": str(cwd_path),
                "stdout": stdout,
                "stderr": stderr,
                "truncated": stdout_truncated or stderr_truncated,
            },
        )

    try:
        cp, stage_status, stderr_text = _run(cmd)
    except subprocess.TimeoutExpired as e:
        raise _timed_out(e) from e
    except CommandCancelledError as e:
        raise _cancelled(e) from e
    except CommandCleanupError as e:
        raise _cleanup_failed(e) from e
    except Exception as e:  # noqa: BLE001
        raise ShellError(f"Failed to run command: {e}") from e

    effective_cmd = cmd
    # Before the output is cut: its rest wouldn't say to which file it belongs.
    printed, secret_files = shown(cp.stdout or "")
    stdout, stdout_truncated = _truncate(printed)
    complained, more_secret_files = shown(stderr_text)
    stderr, stderr_truncated = _truncate(complained)
    truncated = stdout_truncated or stderr_truncated or getattr(cp, "inspection_truncated", False)

    # A plain command (no top-level pipe) has a one-element status list equal to
    # its exit code. A pipeline whose per-stage status could not be observed
    # leaves the list as None so the classifier falls back to a single re-run.
    if stage_status is None and not command_has_top_level_pipe(effective_cmd):
        stage_status = [cp.returncode]
    pipeline_stages = split_top_level_pipeline(effective_cmd) or [effective_cmd]

    return {
        "cmd": cmd,
        "effective_cmd": effective_cmd,
        "cwd": str(cwd_path),
        "exit_code": cp.returncode,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": truncated,
        **secret_files_note([*secret_files, *more_secret_files], instead=SECRET_CHANGES_NOTE),
        **_held_names_note(runner, base, stdout),
        **(_commit_name_note(cmd) if cp.returncode == 0 else {}),
        **({"sandbox_policy": cp.sandbox_policy} if getattr(cp, "sandbox_policy", None) else {}),
        **(
            {"execution_context": cp.execution_context}
            if getattr(cp, "execution_context", None)
            else {}
        ),
        **({"git_observation": cp.git_observation} if getattr(cp, "git_observation", None) else {}),
        **(
            {"execution_backend": cp.inspection_backend}
            if getattr(cp, "inspection_backend", None)
            else {}
        ),
        **(
            {"host_launcher_unavailable": True}
            if getattr(cp, "host_launcher_unavailable", False) is True
            else {}
        ),
        "pipeline_stages": pipeline_stages,
        "pipeline_stage_status": stage_status,
        "verification_execution_scope": execution_scope_fingerprint(runner),
    }
