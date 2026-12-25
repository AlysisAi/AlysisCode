"""Commands that already ran into their time limit in this turn."""

from __future__ import annotations

from typing import Any

from ..tools_assembly import shell_run_timeout_guidance, shell_run_timeout_seconds
from .exploration import _tool_call_retry_key

# Like any call that failed twice with the same arguments (MAX_IDENTICAL_TOOL_CALL_FAILURES).
MAX_TIME_OUTS = 2
_QUESTIONS = frozenset({"request_user_input", "wait_user_input"})


class TimedOutCommands:
    """Keeps a command that never ends from being started over and over.

    The limit is one of a call's arguments, so the same command with another limit is not an
    identical call. It is the same wait, though, unless the limit is longer than every one that
    ran out before. A change to a file can make the command end, and so can something that the
    person did and now says, so the caller clears this then."""

    def __init__(self) -> None:
        self._seen: dict[str, tuple[int, float]] = {}

    @staticmethod
    def _command(name: str, arguments: Any) -> tuple[str, float] | None:
        if name != "shell_run" or not isinstance(arguments, dict):
            return None
        rest = {key: value for key, value in arguments.items() if key != "timeout_s"}
        limit = shell_run_timeout_seconds(arguments.get("timeout_s"))
        return _tool_call_retry_key(name, rest), limit

    def note(self, name: str, arguments: Any, result: Any) -> None:
        """Take in how a call that ran has ended."""
        if name in _QUESTIONS and isinstance(result, dict) and result.get("status") == "answered":
            self.clear()
            return
        command = self._command(name, arguments)
        if command is None or not isinstance(result, dict):
            return
        key, limit = command
        if result.get("timed_out") is True:
            count, longest = self._seen.get(key, (0, 0.0))
            self._seen[key] = (count + 1, max(longest, limit))
        elif result.get("exit_code") is not None:
            self._seen.pop(key, None)

    def refusal(self, name: str, arguments: Any) -> dict[str, Any] | None:
        """The result for a call that would only wait for the same limit again, else None."""
        command = self._command(name, arguments)
        count, longest = self._seen.get(command[0], (0, 0.0)) if command else (0, 0.0)
        if command is None or count < MAX_TIME_OUTS or command[1] > longest:
            return None
        return {
            "error_code": "repeated_time_out",
            "error": (
                f"Not started: this command already reached its time limit {count} times, the "
                f"longest after {longest:g}s, and no file was changed since. "
                f"{shell_run_timeout_guidance(longest)}"
            ),
            "dispatched": False,
            "dispatch_state": "not_dispatched",
        }

    def clear(self) -> None:
        self._seen.clear()
