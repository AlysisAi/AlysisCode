"""When a model is told that it only repeats a step, and when a turn without news ends."""

from __future__ import annotations

from typing import Any

import pytest

from alysis_code.agent.turn.repeated_outcomes import (
    MAX_QUICK_ROUNDS_WITHOUT_NEWS,
    MAX_SAME_OUTCOMES,
    MAX_SAME_STEPS_ELSEWHERE,
    MAX_SAME_WAITS,
    MAX_SLOW_ROUNDS_WITHOUT_NEWS,
    RepeatedOutcomes,
)


def _told_at(name: str, arguments: Any, result: Any, *, reads: bool = False) -> int | None:
    """At which call the model is told that it repeats itself, when nothing else happens."""
    outcomes = RepeatedOutcomes()
    for count in range(100):
        if outcomes.note(name, arguments, result(count), seconds=0.1, reads=reads) is not None:
            return count + 1
    return None


def _rounds(*calls: tuple[str, Any, Any], seconds: float) -> int:
    """How many rounds a turn goes on that makes these calls in turn, one a round."""
    outcomes = RepeatedOutcomes()
    for count in range(5000):
        name, arguments, result = calls[count % len(calls)]
        outcomes.note(name, arguments, result, seconds=seconds, reads=False)
        if outcomes.end_round():
            return count + 1
    raise AssertionError("the turn never ends")


@pytest.mark.parametrize(
    ("name", "arguments", "result"),
    [
        ("fs_read", {"path": "λίστα.md"}, {"content": "γάλα"}),
        ("shell_run", {"cmd": "git status"}, {"exit_code": 0, "stdout": "clean"}),
        ("web_search", {"query": "天气"}, {"results": []}),
    ],
)
def test_the_same_call_with_the_same_result_is_named(
    name: str, arguments: Any, result: Any
) -> None:
    assert _told_at(name, arguments, lambda _: result) == MAX_SAME_OUTCOMES
    # A clock in the result is no news.
    clocks = {"runtime_s": 1.0, "elapsed_ms": 5, "dispatch_overhead_seconds": 0.1}
    timed = lambda n: {**result, **{key: value + n for key, value in clocks.items()}}  # noqa: E731
    assert _told_at(name, arguments, timed) == MAX_SAME_OUTCOMES


@pytest.mark.parametrize(
    ("name", "result"),
    [
        ("shell_output", {"status": "running", "lines": []}),
        ("subagent_wait", {"wait_pending": True, "results": {}}),
        ("subagent_status", {"children": [{"state": "running"}]}),
    ],
)
def test_what_goes_on_by_itself_can_be_looked_at_more_often(name: str, result: Any) -> None:
    assert _told_at(name, {"id": "p1"}, lambda _: result) == MAX_SAME_WAITS


_LOOK = ("shell_run", {"cmd": "./status"}, {"exit_code": 0, "stdout": "σε εξέλιξη"})


def test_a_turn_without_news_goes_on_for_very_long_and_ends() -> None:
    # The first round is news.
    assert _rounds(_LOOK, seconds=0.1) == 1 + MAX_QUICK_ROUNDS_WITHOUT_NEWS >= 200
    # Rounds that take their time may be waiting, and may be a slow PC.
    assert _rounds(_LOOK, seconds=10.0) == 1 + MAX_SLOW_ROUNDS_WITHOUT_NEWS >= 1000
    # Several steps in turn are a loop as well, on a slow PC too.
    loop = [("fs_read", {"path": f"{n}.txt"}, {"content": "γεια"}) for n in range(4)]
    assert _rounds(*loop, seconds=0.1) == 4 + MAX_QUICK_ROUNDS_WITHOUT_NEWS
    assert _rounds(*loop, seconds=8.0) == 4 + MAX_SLOW_ROUNDS_WITHOUT_NEWS


def test_a_turn_with_news_now_and_then_never_ends() -> None:
    outcomes = RepeatedOutcomes()
    name, arguments, result = _LOOK
    for count in range(1000):
        done = {"exit_code": 0, "stdout": "κομμάτι " + "α" * count}
        news = count % (MAX_QUICK_ROUNDS_WITHOUT_NEWS // 2) == 0
        outcomes.note(name, arguments, done if news else result, seconds=0.1, reads=False)
        assert outcomes.end_round() is False


def test_a_program_whose_numbers_change_may_have_news() -> None:
    tests = lambda n: {"exit_code": 1, "stdout": f"1 failed, 12 passed in {n}.{n}3s"}  # noqa: E731
    assert _told_at("shell_run", {"cmd": "pytest"}, tests) is None
    # That is no news for the turn, or a loop with a clock in it would never end.
    outcomes = RepeatedOutcomes()
    ended = 0
    while not outcomes.end_round():
        ended += 1
        outcomes.note("shell_run", {"cmd": "pytest"}, tests(ended), seconds=0.1, reads=False)
    assert MAX_QUICK_ROUNDS_WITHOUT_NEWS <= ended <= MAX_QUICK_ROUNDS_WITHOUT_NEWS + 1


@pytest.mark.parametrize("name", ["embedded_browser_key", "browser_click", "mcp__phone__swipe"])
def test_a_step_on_a_page_or_in_an_app_may_be_repeated_more_often(name: str) -> None:
    assert _told_at(name, {"key": "PageDown"}, lambda _: {"ok": True}) == MAX_SAME_STEPS_ELSEWHERE


def test_an_app_that_is_only_read_counts_like_a_file() -> None:
    result = {"result": "Καμία νέα παραγγελία"}
    assert _told_at("mcp__shop__orders", {}, lambda _: result, reads=True) == MAX_SAME_OUTCOMES


@pytest.mark.parametrize(
    ("name", "arguments", "result"),
    [
        ("fs_read", {"path": "b.txt"}, {"content": "νέο"}),
        ("fs_read", {"path": "a.txt"}, {"content": "άλλαξε"}),
        ("fs_read", {"path": "c.txt"}, {"error": "not found"}),
        ("request_user_input", {"question": "Να συνεχίσω;"}, {"status": "answered"}),
    ],
)
def test_something_new_starts_the_count_again(name: str, arguments: Any, result: Any) -> None:
    outcomes = RepeatedOutcomes()
    look = ("fs_read", {"path": "a.txt"}, {"content": "ίδιο"})
    told = [outcomes.note(*look, seconds=0.1, reads=True) for _ in range(MAX_SAME_OUTCOMES)]
    assert told[-1] is not None and told[:-1] == [None] * (MAX_SAME_OUTCOMES - 1)
    assert outcomes.note(name, arguments, result, seconds=0.1, reads=True) is None
    assert outcomes.note(*look, seconds=0.1, reads=True) is None


def test_a_call_that_did_not_run_counts_for_nothing() -> None:
    outcomes = RepeatedOutcomes()
    look = ("fs_read", {"path": "a.txt"}, {"content": "ίδιο"})
    for _ in range(MAX_SAME_OUTCOMES):
        outcomes.note(*look, seconds=0.1, reads=True)
    refused = {"error": "x", "dispatched": False}
    assert outcomes.note("fs_read", {"path": "b.txt"}, refused, seconds=0.0, reads=True) is None
    assert outcomes.note(*look, seconds=0.1, reads=True) is not None
