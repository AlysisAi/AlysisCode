"""Stricter Permissions chosen while a reply runs hold from its next step, not from the next message.

The real bridge and session, with an in-process model.
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from alysis_code.agent.stricter_permissions import is_stricter
from alysis_code.agent.subagent_execution import SubagentCoordinator, _ChildCancellationToken
from alysis_code.config import load_config
from alysis_code.ide.stdio_bridge import _refresh_agent_session_config
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.sandbox_settings import resolve_shell_sandbox_settings
from alysis_code.verify_gate import resolve_verify_sandbox_mode
from tests.test_ide_interrupted_chats import CHAT, _Model
from tests.test_ide_interrupted_chats import engines as _engines_fixture

engines = _engines_fixture


def _create(engine: Any, mode: str, *, yes: bool | None = None) -> Any:
    engine.call(
        "session.create",
        session_id=CHAT,
        workspace=os.fspath(engine.workspace),
        session_dir=os.fspath(engine.logs),
        mode=mode,
        yes=mode == "fullaccess" if yes is None else yes,
    )
    return engine.bridge._sessions[CHAT]


def _write(number: int) -> LLMResponse:
    arguments = {"path": f"σημείωση-{number}.txt", "content": "γεια"}
    call = ToolCall(id=f"w{number}", name="fs_write", arguments=arguments)
    return LLMResponse(content="", tool_calls=[call], raw={})


def _results(model: _Model) -> list[str]:
    return [str(m["content"]) for m in model.requests[-1] if m.get("role") == "tool"]


@pytest.mark.parametrize(
    ("before", "chosen", "asks"),
    [
        ("fullaccess", "review", True),
        ("auto", "review", True),
        ("fullaccess", "readonly", False),
        ("review", "readonly", False),
    ],
)
def test_the_running_reply_takes_over_a_stricter_choice(
    engines, before: str, chosen: str, asks: bool
) -> None:
    model = _Model("Σταμάτησα εδώ.")
    engine = engines(model)
    session = _create(engine, before)
    offered: list[set[str]] = []

    def during(*, tools=None, **_kwargs):
        offered.append({tool["function"]["name"] for tool in tools or []})
        if len(offered) == 1:
            status = engine.call("session.setMode", session_id=CHAT, mode=chosen, during_turn=True)
            assert status["next_step_mode"] == chosen
            # Nothing of the running step changes, and this call hasn't started yet.
            return _write(1)
        return _write(2) if asks and len(offered) == 2 else None

    model.during = during
    job = engine.send("Γράψε μια σημείωση")
    if asks:
        deadline = time.monotonic() + 20
        while not (pending := list(session.pending_approvals)):
            assert time.monotonic() < deadline, "the step was never asked about"
            time.sleep(0.01)
        assert not list(engine.workspace.glob("*.txt"))
        engine.call(
            "approval.respond",
            session_id=CHAT,
            approval_id=pending[0],
            allow=False,
            allow_for_session=False,
        )
    assert engine.settled(job)["status"] == "completed"

    assert not list(engine.workspace.glob("*.txt"))
    assert "permissions_changed" in _results(model)[0]
    assert ("fs_write" in offered[0], "fs_write" in offered[1]) == (True, asks)
    assert session.mode == session.agent_session.mode == chosen
    assert session.agent_session.stricter_permissions is None


@pytest.mark.parametrize("chosen", ["auto", "review"])
def test_commands_get_the_sandbox_back_after_full_access(engines, monkeypatch, chosen) -> None:
    """The host starts a Full access reply with an environment that turns the sandbox off."""
    for name in ("ALYSIS_SHELL_SANDBOX_MODE", "ALYSIS_VERIFY_SANDBOX_MODE"):
        monkeypatch.setenv(name, "off")
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_FALLBACK", "refuse")
    model = _Model("Fertig.")
    engine = engines(model)
    session = _create(engine, "fullaccess").agent_session
    assert session.command_sandbox_settings.mode == "off"

    def during(**_kwargs):
        model.during = None
        engine.call("session.setMode", session_id=CHAT, mode=chosen, during_turn=True)
        return _write(1)

    model.during = during
    engine.settled(engine.send("Prüfe das Projekt"))

    held = [
        session.command_sandbox_settings,
        session.shell_runner.execution_settings,
        session.terminal_manager._settings,
        resolve_shell_sandbox_settings(session.cfg),
    ]
    assert {(s.mode, s.unavailable_fallback) for s in held} == {("strict", "ask")}
    assert resolve_verify_sandbox_mode(session.cfg) == "strict"
    # Settings read again from the file say nothing about this choice.
    _refresh_agent_session_config(session, load_config())
    assert resolve_shell_sandbox_settings(session.cfg).mode == "strict"


def test_a_step_that_already_runs_ends_and_the_rest_of_its_batch_waits(
    engines, monkeypatch
) -> None:
    model = _Model("Έγινε το πρώτο.")
    engine = engines(model)
    session = _create(engine, "fullaccess").agent_session
    tool = session.tools["fs_write"]

    def write(arguments):
        engine.call("session.setMode", session_id=CHAT, mode="readonly", during_turn=True)
        return tool.run(arguments)

    monkeypatch.setitem(session.tools, "fs_write", replace(tool, run=write))

    def during(**_kwargs):
        model.during = None
        return replace(_write(1), tool_calls=[*_write(1).tool_calls, *_write(2).tool_calls])

    model.during = during
    engine.settled(engine.send("写两张便条"))

    assert [path.name for path in engine.workspace.glob("*.txt")] == ["σημείωση-1.txt"]
    first, second = _results(model)
    assert "permissions_changed" not in first and "permissions_changed" in second


def test_a_choice_made_in_the_last_step_holds_for_the_next_message(engines) -> None:
    model = _Model()
    engine = engines(model)
    session = _create(engine, "auto")

    def last(**_kwargs):
        engine.call("session.setMode", session_id=CHAT, mode="readonly", during_turn=True)
        model.during = None

    model.during = last
    engine.settled(engine.send("Γεια"))

    model.during = lambda **_: _write(1) if len(model.requests) == 2 else None
    engine.settled(engine.send("Γράψε μια σημείωση"))
    assert not list(engine.workspace.glob("*.txt"))
    assert session.mode == "readonly"


@pytest.mark.parametrize(
    ("before", "chosen", "params"),
    [
        ("review", "auto", {"during_turn": True}),
        ("auto", "auto", {"during_turn": True}),
        ("auto", "readonly", {}),
    ],
)
def test_any_other_choice_still_waits_for_the_reply(engines, before, chosen, params) -> None:
    model = _Model()
    engine = engines(model)
    session = _create(engine, before)

    def during(**_kwargs):
        model.during = None
        reply = engine.ask("session.setMode", session_id=CHAT, mode=chosen, **params)
        assert reply["error"]["code"] == "session_busy"

    model.during = during
    engine.settled(engine.send("Γεια"))
    assert session.mode == before and session.agent_session.stricter_permissions is None


def test_the_reply_ends_when_its_tools_cannot_be_built_again(engines, monkeypatch) -> None:
    from alysis_code.ide import stdio_bridge

    model = _Model()
    engine = engines(model)
    session = _create(engine, "fullaccess").agent_session

    def during(**_kwargs):
        engine.call("session.setMode", session_id=CHAT, mode="review", during_turn=True)
        return _write(1)

    def broken(*_args):
        raise RuntimeError("no tools")

    monkeypatch.setattr(stdio_bridge, "_apply_agent_session_mode", broken)
    model.during = during
    assert engine.settled(engine.send("Γράψε μια σημείωση"))["status"] == "failed"
    assert len(model.requests) == 1
    assert not list(engine.workspace.glob("*.txt"))
    assert session.stricter_permissions is not None


@pytest.mark.parametrize(
    ("way", "moment"),
    [
        ("together", "while the model thinks"),
        ("together", "before they start"),
        ("together", "after they start"),
        ("alone", "before they start"),
        ("in the background", "before they start"),
    ],
)
def test_no_helper_goes_on_with_what_the_person_took_back(engines, way, moment) -> None:
    model = _Model("Τέλος.")
    engine = engines(model)
    for command in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "αρχή"]):
        named = ["-c", "user.name=a", "-c", "user.email=a@example.invalid"]
        subprocess.run(["git", *named, *command], cwd=engine.workspace, check=True)
    session = _create(engine, "fullaccess").agent_session
    helpers = session.subagent_coordinator
    name = next(n for n, one in session.subagent_registry.items() if one.mode != "readonly")
    offered: list[set[str]] = []

    def choose() -> None:
        engine.call("session.setMode", session_id=CHAT, mode="readonly", during_turn=True)

    start = {"together": "submit_parallel_batch", "alone": "run_foreground"}.get(way, "spawn")
    real = getattr(helpers, start)

    def starting(*args: Any, **kwargs: Any) -> Any:
        if moment == "before they start":
            choose()
        started = real(*args, **kwargs)
        if moment == "after they start":
            choose()
        return started

    setattr(helpers, start, starting)

    def during(*, tools=None, **_kwargs):
        offered.append({tool["function"]["name"] for tool in tools or []})
        if len(offered) > 1:
            return None
        if moment == "while the model thinks":
            choose()
        calls = [
            ToolCall(
                id=f"h{number}",
                name="subagent_run" if way != "in the background" else "subagent_spawn",
                arguments={
                    "name": name,
                    "task": f"Γράψε το αρχείο {number}",
                    "workspace_view": "isolated",
                },
            )
            for number in range(2 if way == "together" else 1)
        ]
        return LLMResponse(content="", tool_calls=calls, raw={})

    model.during = during
    assert engine.settled(engine.send("Ξεκίνα"))["status"] == "completed"

    children = list(helpers._children.values())
    results = _results(model)
    assert all("fs_write" not in names for names in offered[1:])
    if moment == "after they start":
        assert len(children) == 2 and all(one.cancellation_token.is_cancelled for one in children)
        assert not any("permissions_changed" in result for result in results)
    else:
        assert not children
        assert results and all("permissions_changed" in result for result in results)


def _helpers(name: str, *numbers: int, tool: str = "subagent_run") -> LLMResponse:
    calls = [
        ToolCall(id=f"h{number}", name=tool, arguments={"name": name, "task": f"βοηθός {number}"})
        for number in numbers
    ]
    return LLMResponse(content="", tool_calls=calls, raw={})


def _asked_by_a_helper(messages: list[dict[str, Any]]) -> bool:
    return any(m["role"] == "user" and "βοηθός" in str(m["content"]) for m in messages)


@pytest.mark.parametrize(("sandbox_kept", "asked"), [(False, 1), (True, 2)])
def test_a_helper_without_the_sandbox_that_now_holds_is_stopped(
    engines, monkeypatch, sandbox_kept, asked
) -> None:
    """A helper works in "Ask if risky" also under Full access, but without a sandbox there."""
    for name in ("ALYSIS_SHELL_SANDBOX_MODE", "ALYSIS_VERIFY_SANDBOX_MODE"):
        monkeypatch.setenv(name, "strict" if sandbox_kept else "off")
    model = _Model("Τέλος.")
    engine = engines(model)
    session = _create(engine, "fullaccess", yes=False).agent_session
    asked_by_helpers: list[Any] = []

    def during(*, messages, **_kwargs):
        if _asked_by_a_helper(messages):
            asked_by_helpers.append(messages)
            if len(asked_by_helpers) == 1:
                engine.call("session.setMode", session_id=CHAT, mode="auto", during_turn=True)
                call = ToolCall(id="l", name="fs_list", arguments={"path": "."})
                return LLMResponse(content="", tool_calls=[call], raw={})
        elif not _results(model):
            return _helpers("general", 1)
        return None

    model.during = during
    engine.settled(engine.send("Ζήτησε βοήθεια"))

    [child] = session.subagent_coordinator._children.values()
    assert child.sub_session.mode == session.mode == "auto"
    assert child.sub_session.command_sandbox_settings.mode == ("strict" if sandbox_kept else "off")
    assert child.cancellation_token.is_cancelled is not sandbox_kept
    assert len(asked_by_helpers) == asked

    # The next helper has the sandbox.
    model.during = lambda *, messages, **_: (
        _helpers("general", 2)
        if not _asked_by_a_helper(messages) and len(_results(model)) == 1
        else None
    )
    engine.settled(engine.send("Ξανά"))
    _, child = session.subagent_coordinator._children.values()
    assert child.sub_session.command_sandbox_settings.mode == "strict"
    assert not child.cancellation_token.is_cancelled


def test_a_helper_that_runs_no_commands_goes_on_without_a_sandbox(engines, monkeypatch) -> None:
    for name in ("ALYSIS_SHELL_SANDBOX_MODE", "ALYSIS_VERIFY_SANDBOX_MODE"):
        monkeypatch.setenv(name, "off")
    model = _Model("Βρήκα το αρχείο.")
    engine = engines(model)
    _create(engine, "fullaccess")

    def during(*, messages, **_kwargs):
        if _asked_by_a_helper(messages):
            engine.call("session.setMode", session_id=CHAT, mode="auto", during_turn=True)
        elif not _results(model):
            return _helpers("explorer", 1)
        return None

    model.during = during
    engine.settled(engine.send("Ζήτησε βοήθεια"))
    [result] = _results(model)
    assert "Βρήκα το αρχείο." in result


@pytest.mark.parametrize("by_helper", [False, True])
def test_the_choice_holds_over_a_client_that_answers_yes(engines, monkeypatch, by_helper) -> None:
    """``yes`` answers what "Ask if risky" asks about, and the person has just chosen to be asked."""
    # Nothing but ``yes`` sets the helper apart here.
    for name in ("ALYSIS_SHELL_SANDBOX_MODE", "ALYSIS_VERIFY_SANDBOX_MODE"):
        monkeypatch.setenv(name, "strict")
    model = _Model("Τέλος.")
    engine = engines(model)
    session = _create(engine, "fullaccess", yes=True)
    note = engine.workspace / "σημείωση.txt"
    note.write_text("γεια", encoding="utf-8")
    delete = ToolCall(id="d", name="fs_delete", arguments={"path": note.name})
    chosen: list[Any] = []

    def choose() -> None:
        chosen.append(
            engine.call("session.setMode", session_id=CHAT, mode="auto", during_turn=True)
        )

    def during(*, messages, **_kwargs):
        if _asked_by_a_helper(messages):
            if not chosen:
                choose()
                return LLMResponse(content="", tool_calls=[delete], raw={})
            return None
        done = len(_results(model))
        if by_helper:
            return _helpers("general", 1) if done == 0 else None
        if done == 0:
            choose()
            look = ToolCall(id="l", name="fs_list", arguments={"path": "."})
            return LLMResponse(content="", tool_calls=[look], raw={})
        return LLMResponse(content="", tool_calls=[delete], raw={}) if done == 1 else None

    model.during = during
    job = engine.send("Καθάρισε")
    if not by_helper:
        deadline = time.monotonic() + 20
        while not (pending := list(session.pending_approvals)):
            assert time.monotonic() < deadline, "the deletion was never asked about"
            time.sleep(0.01)
        engine.call(
            "approval.respond",
            session_id=CHAT,
            approval_id=pending[0],
            allow=False,
            allow_for_session=False,
        )
    engine.settled(job)
    assert chosen and not session.agent_session.yes
    for child in session.agent_session.subagent_coordinator._children.values():
        assert child.cancellation_token.is_cancelled


def test_only_helpers_that_may_do_more_are_stopped() -> None:
    coordinator = SubagentCoordinator.__new__(SubagentCoordinator)
    launcher = SimpleNamespace(parent_mode_normalized="fullaccess", yes=False)
    done = SimpleNamespace(done=lambda: False)

    def child(mode: str | None, token: Any) -> Any:
        started = SimpleNamespace(mode=mode) if mode else None
        return SimpleNamespace(
            completion=done, cancellation_token=token, sub_session=started, launcher=launcher
        )

    coordinator._children = {
        "looks": child("readonly", _ChildCancellationToken()),
        "asks": child("review", _ChildCancellationToken()),
        "writes": child("auto", _ChildCancellationToken()),
        "waits": child(None, _ChildCancellationToken()),
        "the turn itself": child("auto", object()),
    }
    from threading import RLock

    coordinator._lock = RLock()
    stopped: list[Any] = []
    coordinator.cancel = lambda **kwargs: stopped.append(kwargs)  # type: ignore[method-assign]
    coordinator.stop_looser_than("review")
    assert stopped == [{"run_id": ["writes", "waits"], "wait_for_running": False}]
    coordinator.stop_looser_than("fullaccess")
    assert len(stopped) == 1


def test_which_mode_is_stricter() -> None:
    order = ["readonly", "review", "auto", "fullaccess"]
    for index, mode in enumerate(order):
        assert [is_stricter(mode, than) for than in order] == [
            other > index for other in range(len(order))
        ]
    assert not is_stricter("whatever", "fullaccess") and not is_stricter("review", "")
