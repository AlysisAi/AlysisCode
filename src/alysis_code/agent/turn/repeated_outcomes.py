"""Steps that a turn already took, and that ended the same way each time."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from ...tools.registry import get_builtin_tool_metadata
from .exploration import _tool_call_retry_key
from .timed_out_commands import QUESTIONS

# The model is told once the same call gave the same result this often, with nothing new in
# between.
MAX_SAME_OUTCOMES = 3
# A step in an app, on a page or on a screen may move something on that its result doesn't
# tell, as a key press or a scroll does.
MAX_SAME_STEPS_ELSEWHERE = 10
# Something that takes its time is waited for by looking again.
MAX_SAME_WAITS = 20
# The turn ends only after this many rounds of tool calls in a row without anything new. Watching
# something that takes long looks the same as a loop from here, so the limit is far away, and
# farther for rounds that take their time.
MAX_QUICK_ROUNDS_WITHOUT_NEWS = 200
MAX_SLOW_ROUNDS_WITHOUT_NEWS = 1000
SLOW_ROUND_SECONDS = 5.0

_CLOCKS = frozenset({"dispatch_overhead_seconds", "duration_ms", "elapsed_ms", "runtime_s"})
_NUMBER = re.compile(r"\d+(?:[.,:]\d+)*")
_ELSEWHERE = frozenset({"browser", "ide"})
_RUNS = frozenset({"shell", "verify"})
_LOOKS_AT_RUNNING = frozenset({"background", "read"})
_LOOKS_AT_HELPERS = frozenset({"subagent_status", "subagent_wait"})


@dataclass(slots=True)
class _Repeats:
    outcome: str
    count: int = 1


def _without_clocks(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_clocks(item) for key, item in value.items() if key not in _CLOCKS}
    return [_without_clocks(item) for item in value] if isinstance(value, list) else value


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _limit(name: str, *, reads: bool) -> int:
    tool = get_builtin_tool_metadata(name)
    if tool is None:
        return MAX_SAME_OUTCOMES if reads else MAX_SAME_STEPS_ELSEWHERE
    if name in _LOOKS_AT_HELPERS or _LOOKS_AT_RUNNING.issubset(tool.categories):
        # How a program or a helper stands that goes on by itself.
        return MAX_SAME_WAITS
    if not _ELSEWHERE.isdisjoint(tool.categories):
        return MAX_SAME_STEPS_ELSEWHERE
    return MAX_SAME_OUTCOMES


class RepeatedOutcomes:
    """Tells a model that goes round in a loop, and ends a turn that never leaves one.

    A repeated call always runs: what it looks at may have changed since, and only the call can
    tell. When it gives what it gave before, its result says so. A turn ends only after very many
    rounds in a row that showed nothing new. A result not seen before, a call not made before or a
    word from the person starts both counts again.

    A program's result that differs in its numbers only, as in how long it took, may be news or
    not: the model isn't told of a repeat, but the round counts as one without news. Only digests
    are kept."""

    def __init__(self) -> None:
        self._seen: set[tuple[str, str]] = set()
        self._repeats: dict[str, _Repeats] = {}
        self._news = False
        self._round_seconds = 0.0
        # The share of the limit that the rounds without news have used up.
        self._used = Fraction(0)

    def note(
        self, name: str, arguments: Any, result: Any, *, seconds: float, reads: bool
    ) -> str | None:
        """Take in how a call has ended. Gives what to tell the model when it only repeats."""
        self._round_seconds += max(0.0, seconds)
        if not isinstance(result, dict) or result.get("dispatched") is False:
            return None
        if name in QUESTIONS and result.get("status") == "answered":
            self.clear()
            return None
        key = _tool_call_retry_key(name, arguments)
        text = json.dumps(_without_clocks(result), sort_keys=True, default=str)
        tool = get_builtin_tool_metadata(name)
        runs = tool is not None and not _RUNS.isdisjoint(tool.categories)
        outcome, shape = _digest(text), _digest(_NUMBER.sub("0", text) if runs else text)
        if (key, shape) not in self._seen:
            self._seen.add((key, shape))
            self._repeats = {key: _Repeats(outcome)}
            self._news = True
            return None
        # Calls that fail have their own, lower limit.
        if "error" in result:
            return None
        repeats = self._repeats.get(key)
        if repeats is None or repeats.outcome != outcome:
            self._repeats[key] = _Repeats(outcome)
            return None
        repeats.count += 1
        if repeats.count < _limit(name, reads=reads):
            return None
        return (
            f"This exact call has now given the same result {repeats.count} times, and no step "
            "since showed anything new. Use the result you have, take a different step, or tell "
            "the person what you found and what is in the way. If you are waiting for something, "
            "wait longer in one call before you look again."
        )

    def end_round(self) -> bool:
        """Close a round of calls. True once the turn has gone round without news for too long."""
        if self._news:
            self._used = Fraction(0)
        else:
            slow = self._round_seconds >= SLOW_ROUND_SECONDS
            self._used += Fraction(
                1, MAX_SLOW_ROUNDS_WITHOUT_NEWS if slow else MAX_QUICK_ROUNDS_WITHOUT_NEWS
            )
        self._news = False
        self._round_seconds = 0.0
        return self._used >= 1

    def clear(self) -> None:
        self._seen.clear()
        self._repeats.clear()
        self._news = True
