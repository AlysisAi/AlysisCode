"""A host that runs a session's commands on a computer it supplies turns the engine's own off."""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from rich.console import Console

from alysis_code.agent.tools_assembly import LOCAL_COMMAND_TOOL_NAMES
from alysis_code.agent_loop import build_tools
from alysis_code.cli_impl.commands.welcome import _session_build_tools_kwargs
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.session_store import SessionStore
from alysis_code.surface.noop_surface import NoopSurface


def _tools(root: Path, *, mode: str, local_commands: bool) -> dict:
    store = SessionStore(
        enabled=False,
        sessions_dir=root / "sessions",
        session_id="local-commands",
        cwd=str(root),
        repo_root=str(root),
    )
    return build_tools(
        root=root,
        console=Console(file=io.StringIO()),
        surface=NoopSurface(),
        store=store,
        mode=mode,
        yes=False,
        shell_runner=HostShellRunner(),
        local_commands=local_commands,
    )


@pytest.mark.parametrize("mode", ["review", "auto", "fullaccess"])
def test_a_session_without_local_commands_offers_no_tool_that_runs_programs_here(
    tmp_path: Path, mode: str
) -> None:
    with_commands = _tools(tmp_path, mode=mode, local_commands=True)
    without = _tools(tmp_path, mode=mode, local_commands=False)
    assert "shell_run" in with_commands
    assert not LOCAL_COMMAND_TOOL_NAMES & set(without)
    # Everything else stays as it was: files, search, questions to the person.
    assert set(without) == set(with_commands) - LOCAL_COMMAND_TOOL_NAMES
    assert {"fs_read", "fs_write", "search_rg"} <= set(without)


def test_the_prompt_says_the_session_runs_no_commands_here() -> None:
    from alysis_code.agent.prompt_context import _shell_execution_context_line

    line = _shell_execution_context_line(None, mode="auto", local_commands=False)
    assert line == "shell_run: disabled in this session."


def test_a_mode_switch_keeps_local_commands_off(tmp_path: Path) -> None:
    from types import SimpleNamespace

    session = SimpleNamespace(
        store=SessionStore(
            enabled=False,
            sessions_dir=tmp_path / "sessions",
            session_id="local-commands",
            cwd=str(tmp_path),
            repo_root=str(tmp_path),
        ),
        root=tmp_path,
        local_commands=False,
    )
    assert _session_build_tools_kwargs(session=session, mode="auto")["local_commands"] is False
    session.local_commands = True
    assert _session_build_tools_kwargs(session=session, mode="auto")["local_commands"] is True


def test_a_subagent_of_such_a_session_has_no_local_commands_either() -> None:
    import inspect

    from alysis_code.agent.subagent_execution import SubagentLauncher

    # The launcher keeps the parent's setting and starts every child session with it.
    assert inspect.signature(SubagentLauncher).parameters["local_commands"].default is True
    source = inspect.getsource(SubagentLauncher)
    assert "local_commands=self.local_commands" in source
