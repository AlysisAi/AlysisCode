"""Noninteractive host probes whose Windows output cannot outlive them."""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from .command_text import decode_command_output
from .git_safe import build_git_cmd, build_git_process_env
from .patient_wait import PatientLimit
from .process_reaping import run_patiently


def _stop_owned_tree(process: subprocess.Popen[bytes]) -> None:
    import psutil

    # Inventory before killing the leader: Windows can otherwise orphan a Git
    # helper that still owns inherited output handles. psutil pins creation time
    # when checking process identity before kill; never kill by executable name.
    descendants: list[psutil.Process] = []
    try:
        descendants = psutil.Process(process.pid).children(recursive=True)
    except psutil.Error:
        pass
    for child in reversed(descendants):
        try:
            child.kill()
        except psutil.Error:
            pass
    try:
        process.kill()
    except OSError:
        pass
    # All waits are bounded, including cleanup. Regular output files need no
    # EOF from descendants we could not inspect or terminate.
    if descendants:
        psutil.wait_procs(descendants, timeout=0.5)
    try:
        process.wait(timeout=0.5)
    except subprocess.TimeoutExpired:
        pass


def run_capture(
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    limit: PatientLimit,
    text: bool = False,
    input: bytes | None = None,  # noqa: A002 - named as in subprocess.run
) -> subprocess.CompletedProcess[bytes] | subprocess.CompletedProcess[str]:
    """Capture a finite, noninteractive probe; raise TimeoutExpired when it is stuck.

    Python's Windows timeout path kills the leader and then drains output with no
    timeout, which an inherited pipe in a surviving descendant can block forever.
    ``run_patiently`` ends the descendants too and bounds that drain. DEVNULL also
    keeps host probes off the IDE protocol stdin.
    """
    result = run_patiently(
        list(args),
        limit=limit,
        input=input,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if not text:
        return result
    return subprocess.CompletedProcess(
        args,
        result.returncode,
        decode_command_output(result.stdout).replace("\r\n", "\n").replace("\r", "\n"),
        decode_command_output(result.stderr).replace("\r\n", "\n").replace("\r", "\n"),
    )


# One question to Git about a folder. A large repository or a busy computer can keep it
# working for long.
_GIT_QUESTION = PatientLimit(quiet_s=5, longest_s=60, busy_s=30)


def run_git_question(
    command: Sequence[str], *, env: Mapping[str, str]
) -> subprocess.CompletedProcess[bytes]:
    """The answer to one question; ``OSError`` also when Git did not get to one."""
    try:
        return run_capture(command, env=env, limit=_GIT_QUESTION)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("Git did not answer in time") from exc


def ask_git(
    root: Path,
    args: list[str],
    *,
    text: bool = False,
    input: bytes | None = None,  # noqa: A002 - named as in subprocess.run
) -> subprocess.CompletedProcess[Any] | None:
    """What Git says about a folder, or None when it said nothing.

    None is no "no": Git is missing or did not get to an answer. A caller falls back to
    what the files say, or passes on that it does not know.
    """
    try:
        return run_capture(
            build_git_cmd(root, args),
            env=build_git_process_env(),
            limit=_GIT_QUESTION,
            text=text,
            input=input,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
