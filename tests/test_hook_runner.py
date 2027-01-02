"""How a hook's command is run, and what its answer does."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import psutil
import pytest

from alysis_code.agent.hook_approval import hook_approval_refusal
from alysis_code.hooks import HookDispatcher, load_resolved_hooks_config, user_hooks_config_path
from alysis_code.hooks.dispatcher import _MAX_ADDED_CONTEXT_CHARS
from alysis_code.surface.types import ApprovalDecision


def _script(tmp_path: Path, name: str, code: str) -> str:
    folder = tmp_path / "με κενά"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text(code, encoding="utf-8")
    return f'"{sys.executable}" "{path}"'


def _dispatcher(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, event: str, command: str, **hook: Any
) -> tuple[HookDispatcher, list[str]]:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "cfg"))
    path = user_hooks_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {"type": "command", "command": command, **hook}
    path.write_text(json.dumps({"hooks": {event: [{"hooks": [entry]}]}}), encoding="utf-8")
    warnings: list[str] = []
    return (
        HookDispatcher(
            config=load_resolved_hooks_config(tmp_path),
            workspace_root=tmp_path,
            repo_root=tmp_path,
            session_id="s",
            mode="auto",
            runtime_kind="interactive_chat",
            warning_callback=warnings.append,
        ),
        warnings,
    )


def _pre_tool(dispatcher: HookDispatcher, tmp_path: Path, content: str = "x") -> Any:
    return dispatcher.fire_pre_tool_use(
        tool_name="fs_write",
        tool_input={"path": "a.txt", "content": content},
        cwd=tmp_path,
        active_workdir_relpath=".",
        step=1,
    )


def test_a_hook_that_takes_too_long_is_ended_with_its_programs_and_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pids = tmp_path / "pids"
    command = _script(
        tmp_path,
        "hang.py",
        "import os, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({os.fspath(pids)!r}, 'w').write(f'{{os.getpid()}} {{child.pid}}')\n"
        "time.sleep(60)\n",
    )
    dispatcher, warnings = _dispatcher(monkeypatch, tmp_path, "PreToolUse", command, timeout=3)

    started = time.monotonic()
    # Larger than a pipe holds: a hook that never reads its input must not hold up the limit.
    result = _pre_tool(dispatcher, tmp_path, content="x" * 300_000)

    assert time.monotonic() - started < 20
    assert result.blocked is False
    assert len(warnings) == 1 and "timed out after 3s" in warnings[0]
    for pid in pids.read_text().split():
        assert not psutil.pid_exists(int(pid)) or (
            psutil.Process(int(pid)).status() == psutil.STATUS_ZOMBIE
        )


def test_a_failed_hook_is_reported_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    command = _script(tmp_path, "fail.py", "import sys; sys.exit('no such luck')")
    dispatcher, warnings = _dispatcher(monkeypatch, tmp_path, "PreToolUse", command)

    _pre_tool(dispatcher, tmp_path)

    assert warnings == ["PreToolUse hook failed with exit code 1: no such luck"]


def test_a_hook_cannot_add_more_context_than_a_chat_can_carry(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    command = _script(
        tmp_path,
        "much.py",
        "import json; print(json.dumps({'additionalContext': ['first', 'z' * 3_000_000]}))",
    )
    dispatcher, warnings = _dispatcher(monkeypatch, tmp_path, "SessionStart", command)

    result = dispatcher.fire_session_start(cwd=tmp_path, active_workdir_relpath=".")

    assert result.additional_system_messages[0] == "first"
    assert sum(map(len, result.additional_system_messages)) < _MAX_ADDED_CONTEXT_CHARS + 100
    assert len(warnings) == 1 and "more context than fits" in warnings[0]


class _Person:
    host_managed_approvals = True

    def __init__(self, decision: ApprovalDecision) -> None:
        self.decision = decision
        self.asked: list[Any] = []

    def request_approval(self, request: Any) -> ApprovalDecision:
        self.asked.append(request)
        return self.decision


def _refusal(surface: Any, *, non_interactive: bool = True) -> str | None:
    return hook_approval_refusal(
        surface=surface,
        non_interactive=non_interactive,
        tool_name="shell_run",
        tool_input={"command": "make deploy"},
        reason="deploys go live",
    )


def test_a_hook_that_asks_gets_the_persons_answer() -> None:
    yes = _Person(ApprovalDecision(allow=True))
    assert _refusal(yes) is None
    assert yes.asked[0].command == "make deploy"
    assert "deploys go live" in yes.asked[0].reason
    # No earlier "always allow" may answer for the person.
    assert yes.asked[0].metadata["mandatory_explicit_approval"] is True

    assert "said no" in str(_refusal(_Person(ApprovalDecision(allow=False, status="denied"))))
    late = _Person(ApprovalDecision(allow=False, status="expired"))
    assert "nobody answered" in str(_refusal(late))


@pytest.mark.parametrize("why", ["cancelled_by_user", "session_closed"])
def test_a_hooks_card_closed_by_a_stop_is_not_the_persons_no(why: str) -> None:
    closed = str(_refusal(_Person(ApprovalDecision(allow=False, status=f"cancelled:{why}"))))
    assert "said no" not in closed and "the turn was stopped" in closed
    assert "deploys go live" in closed


def test_a_hook_that_asks_stops_the_step_where_nobody_can_be_asked() -> None:
    person = _Person(ApprovalDecision(allow=True))
    person.host_managed_approvals = False
    assert "nobody can be asked" in str(_refusal(person))
    assert person.asked == []
