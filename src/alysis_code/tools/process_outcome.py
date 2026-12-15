from __future__ import annotations

from typing import Any

PROCESS_OUTCOME_TOOLS = frozenset(
    {"shell_run", "shell_background", "shell_wait", "shell_output", "shell_kill"}
)


def command_outcome(result: dict[str, Any]) -> str:
    """How a command that reports an exit code ended: "exited", or "stopped" by a kill request.

    The exit code is reported beside this and is not judged here: grep without a match, diff
    with differences and a test run with failing tests all exit non-zero as their answer. A
    command that could not start, timed out or was cancelled has no exit code; its tool call
    fails instead.
    """
    # Background tools serialize the terminal manager's ProcessOutputSnapshot.status.
    return "stopped" if result.get("status") == "killed" else "exited"
