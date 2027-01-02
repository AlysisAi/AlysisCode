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
    assert line.startswith("shell_run: not offered")
    # Only this workspace has no shell. A computer of the owl's own keeps its command tool, and a
    # session without one (a background task, an owl with no computer) isn't told that it has it.
    assert "A computer of your own is apart from it" in line
    assert "if you have a tool that runs commands there, it works" in line
    # An owl took "on your computer" from its person for the person's own.
    assert 'the one the person means by "your computer"' in line
    assert "The person's own computer is another one" in line


def _repo_summary_of(root: Path, *, local_commands: bool) -> str:
    from alysis_code.agent.prompt_context import prepare_session_prompt_context
    from alysis_code.config import AppConfig

    context = prepare_session_prompt_context(
        cfg=AppConfig(model="test-model", skills_enabled=False, web_search_mode="off"),
        root=root,
        mode="review",
        yes=False,
        non_interactive=False,
        verification_enabled=False,
        local_commands=local_commands,
    )
    texts = [str(message["content"]) for message in context.messages if message["role"] == "user"]
    (summary,) = [text for text in texts if text.startswith("Repo summary")]
    return summary


def test_an_empty_folder_of_an_owls_session_says_nothing_of_its_own_files(tmp_path: Path) -> None:
    # An owl read "no top-level files found" and told its person that it had no files, though
    # they were on its own computer.
    summary = _repo_summary_of(tmp_path, local_commands=False)
    assert "nothing found" not in summary
    assert "this session's own folder is empty" in summary
    assert "files on a computer of your own" in summary
    assert _repo_summary_of(tmp_path, local_commands=True) == (
        "Repo summary: (nothing found at the top level)\n"
    )
    # What is in the folder is still listed.
    (tmp_path / "ημερολόγιο.csv").write_text("a,b\n", encoding="utf-8")
    assert "- ημερολόγιο.csv" in _repo_summary_of(tmp_path, local_commands=False)


def test_an_owl_reads_where_its_files_are_and_that_commands_reach_them() -> None:
    import json

    from alysis_code.owl_computer.mcp_server import Server

    out = io.StringIO()
    Server(client=None, out=out).handle(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
    )
    told = json.loads(out.getvalue())["result"]["instructions"]
    assert "Its files are in /workspace, where commands list, read and change them" in told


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
