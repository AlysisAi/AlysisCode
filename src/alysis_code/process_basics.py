"""Small process helpers shared by the command runners.

*Non-interaction.* Nobody is at the keyboard. A command that stops to ask a
question holds its pipe open until the hard kill and spends the rest of the run
answering nothing.

*Liveness.* Whether a process id names a live process, on POSIX and Windows.

Stdlib only, no package imports: the tests load it straight from this file path
in a bare interpreter.
"""

from __future__ import annotations

import errno
import os

# ---------------------------------------------------------------------------
# Defaults for the commands Alysis runs
# ---------------------------------------------------------------------------

# The standard opt-outs for the three ecosystems that prompt most often. apt
# asks about config files and service restarts; git asks for credentials on a
# private remote; pip asks before overwriting. Each one is a silent stall.
COMMAND_ENV_DEFAULTS: dict[str, str] = {
    "DEBIAN_FRONTEND": "noninteractive",
    "GIT_TERMINAL_PROMPT": "0",
    "PIP_NO_INPUT": "1",
    # Python would leave a folder __pycache__ beside the person's files for each small check.
    "PYTHONDONTWRITEBYTECODE": "1",
    # On Windows Python writes into a pipe with the letters of the computer's language only: text
    # in another one ends the program or arrives as "?" and codes.
    "PYTHONIOENCODING": "utf-8",
}


def apply_command_defaults(env: dict[str, str]) -> dict[str, str]:
    """Fill in the defaults for a command that ``env`` does not already set.

    Never overrides. A task that deliberately exports ``DEBIAN_FRONTEND=dialog``
    keeps it -- these are defaults for the unconfigured case, not policy.
    """

    merged = dict(env)
    for key, value in COMMAND_ENV_DEFAULTS.items():
        if key not in merged:
            merged[key] = value
    return merged


# ---------------------------------------------------------------------------
# Liveness
# ---------------------------------------------------------------------------


def pid_alive(pid: object) -> bool:
    """True when ``pid`` names a live process.

    ``os.kill(pid, 0)`` is the POSIX existence probe. It is *not* one on
    Windows, where signal 0 still terminates the target, so that platform takes
    the OpenProcess route instead.
    """

    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if os.name == "nt":  # pragma: no cover - exercised on Windows
        return _windows_pid_alive(pid)
    try:
        os.kill(pid, 0)
    except OSError as exc:
        if exc.errno == errno.EPERM:
            # Alive, just not ours to signal.
            return True
        return False
    return True


def _windows_pid_alive(pid: int) -> bool:  # pragma: no cover - exercised on Windows
    try:
        import ctypes
        from ctypes import wintypes
    except Exception:
        return False
    process_query_limited_information = 0x1000
    still_active = 259
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return int(exit_code.value) == still_active
    finally:
        kernel32.CloseHandle(handle)
