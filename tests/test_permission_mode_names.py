from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest
from rich.console import Console
from typer.testing import CliRunner

from alysis_code import agent_loop
from alysis_code import cli as cli_mod
from alysis_code.cli_impl.commands.startup import _resolve_chat_mode_alias
from alysis_code.cli_impl.permission_modes import (
    PERMISSION_MODE_DETAILS,
    PERMISSION_MODE_LABELS,
    permission_mode_label,
)
from alysis_code.cli_impl.tui.surface import TuiSurface
from alysis_code.cli_impl.tui.transcript import TuiTranscript
from alysis_code.config import load_config, save_config
from alysis_code.surface import RichSurface
from alysis_code.surface.types import ToolEndEvent


def test_every_mode_has_the_desktop_apps_name():
    assert PERMISSION_MODE_LABELS == {
        "readonly": "Read only",
        "review": "Ask first",
        "auto": "Ask if risky",
        "fullaccess": "Full access",
    }
    assert PERMISSION_MODE_DETAILS.keys() == PERMISSION_MODE_LABELS.keys()


@pytest.mark.parametrize("mode", sorted(PERMISSION_MODE_LABELS))
def test_a_mode_is_understood_however_its_name_is_typed(mode):
    label = permission_mode_label(mode)
    spellings = [mode, label, label.upper(), label.replace(" ", "-"), label.replace(" ", "_")]

    assert {_resolve_chat_mode_alias(f" {text} ") for text in spellings} == {mode}


@pytest.mark.parametrize(
    ("before", "mode"),
    [("safe", "review"), ("fast", "auto"), ("read", "readonly"), ("ro", "readonly")]
    + [("full", "fullaccess"), ("1", "review"), ("2", "auto"), ("3", "readonly")]
    + [("4", "fullaccess")],
)
def test_names_the_cli_used_before_still_work(before, mode):
    assert _resolve_chat_mode_alias(before) == mode


@pytest.mark.parametrize("text", ["", "everything", "5", "ask"])
def test_anything_else_is_not_a_mode(text):
    assert _resolve_chat_mode_alias(text) is None


def _finished(exit_code: int) -> ToolEndEvent:
    return ToolEndEvent(
        tool_call_id="1",
        name="shell_run",
        status="done",
        elapsed_ms=5,
        meta={"exit_code": exit_code},
    )


@pytest.mark.parametrize("exit_code", [1, 2, 127, -9])
def test_a_command_that_exits_with_an_error_is_not_shown_as_a_success(exit_code):
    transcript = TuiTranscript()
    TuiSurface(transcript).on_tool_end(_finished(exit_code))
    ((_role, line),) = transcript.entries
    assert "✓" not in line and f"exit code {exit_code}" in line

    output = io.StringIO()
    RichSurface(console=Console(file=output, width=200)).on_tool_end(_finished(exit_code))
    assert f"exit code {exit_code}" in output.getvalue()


def test_a_command_that_exits_cleanly_keeps_its_check_mark():
    transcript = TuiTranscript()
    TuiSurface(transcript).on_tool_end(_finished(0))
    ((_role, line),) = transcript.entries
    assert line.startswith("✓") and "exit code" not in line


def _mode_started_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, command: str, *options: str
) -> str:
    """The mode a real ``alysis`` command opens its session in."""
    started: list[str] = []

    def create_session(**kwargs: object) -> None:
        started.append(str(kwargs["mode"]))
        raise RuntimeError("only the starting mode matters here")

    monkeypatch.setattr(agent_loop, "create_session", create_session)
    workspace = tmp_path / "project"
    workspace.mkdir()
    CliRunner().invoke(
        cli_mod.app,
        [command, "--path", os.fspath(workspace), "--model", "m", "--api-key", "k", "--no-log"]
        + [*options, *(["do it"] if command == "run" else [])],
        input="hello\nexit\n",
    )
    assert len(set(started)) == 1, started
    return started[0]


@pytest.fixture()
def config_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(tmp_path / "data"))
    return tmp_path / "config" / "config.json"


@pytest.mark.parametrize("command", ["chat", "run"])
def test_every_start_is_ask_if_risky(monkeypatch, tmp_path, config_file, command):
    assert _mode_started_in(monkeypatch, tmp_path, command) == "auto"


@pytest.mark.parametrize("command", ["chat", "run"])
def test_a_mode_given_on_the_command_line_wins(monkeypatch, tmp_path, config_file, command):
    assert _mode_started_in(monkeypatch, tmp_path, command, "--mode", "readonly") == "readonly"


@pytest.mark.parametrize("command", ["chat", "run"])
@pytest.mark.parametrize("left_behind", ["review", "fullaccess"])
def test_a_mode_an_older_release_saved_is_ignored_and_dropped(
    monkeypatch, tmp_path, config_file, command, left_behind
):
    config_file.parent.mkdir()
    config_file.write_text(json.dumps({"default_mode": left_behind, "reply_language": "el"}))

    assert _mode_started_in(monkeypatch, tmp_path, command) == "auto"

    save_config(load_config())
    saved = json.loads(config_file.read_text(encoding="utf-8"))
    assert "default_mode" not in saved
    assert saved["reply_language"] == "el"
