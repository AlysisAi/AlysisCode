"""A settings file Alysis can't use is named in plain words, and never lost."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alysis_code.cli import app
from alysis_code.config import (
    ConfigError,
    config_path,
    config_transaction,
    load_config,
    save_config,
)
from alysis_code.ide.stdio_bridge import StdioBridge

DAMAGED = {
    "unreadable": ('{"model": "m", ', "Failed to read config: "),
    "wrong type": ('{"model": "m", "max_steps": "lots"}', "Invalid setting max_steps in "),
    "wrong nested type": (
        '{"subagent_orchestration": {"helpers_enabled": "maybe"}}',
        "Invalid setting subagent_orchestration.helpers_enabled in ",
    ),
}


@pytest.fixture(params=DAMAGED.values(), ids=list(DAMAGED))
def damaged(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, str]:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    text, message = request.param
    config_path().parent.mkdir(parents=True)
    config_path().write_text(text, encoding="utf-8")
    return text, message + str(config_path())


def test_loading_names_the_file_and_the_setting(damaged: tuple[str, str]) -> None:
    with pytest.raises(ConfigError) as error:
        load_config()

    assert str(error.value).startswith(damaged[1])


@pytest.mark.parametrize(
    "command", [["config", "show"], ["config", "set", "max_steps", "5"], ["profile", "list"]]
)
def test_command_says_what_is_wrong_and_leaves_the_file(
    damaged: tuple[str, str], command: list[str]
) -> None:
    result = CliRunner().invoke(app, command)

    assert result.exit_code == 2
    assert not isinstance(result.exception, ConfigError)  # No traceback for the person to read.
    assert damaged[1] in " ".join(result.output.replace("\n", "").split())
    assert config_path().read_text(encoding="utf-8") == damaged[0]


def test_app_hears_why_a_chat_cannot_start(damaged: tuple[str, str], tmp_path: Path) -> None:
    out = io.StringIO()
    request = {
        "protocol_version": "1",
        "id": "create",
        "method": "session.create",
        "params": {"workspace": os.fspath(tmp_path)},
    }

    StdioBridge(stdout=out).process_line(json.dumps(request) + "\n")

    error = json.loads(out.getvalue())["error"]
    assert error["code"] == "config_error"
    assert error["message"].startswith(damaged[1])


@pytest.mark.parametrize("blocked", ["file", "folder"])
def test_settings_that_cannot_be_written_are_said_plainly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: str
) -> None:
    folder = tmp_path / "config"
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(folder))
    if blocked == "file":

        def refuse(*_args: object) -> None:
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr("alysis_code.atomic_io.os.replace", refuse)
    else:
        folder.write_text("a file where the folder belongs", encoding="utf-8")

    result = CliRunner().invoke(app, ["config", "set", "max_steps", "5"])

    assert result.exit_code == 2, result.output
    assert "Could not save settings to" in result.output
    assert "Traceback" not in result.output


@pytest.fixture
def folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    return tmp_path / "config"


CUT_SHORT = pytest.mark.parametrize(
    "damage",
    [b"", b"\0" * 900, b'{"max_steps": 7, "mod', b"[]"],
    ids=["empty", "zeros", "half", "no settings"],
)


@CUT_SHORT
def test_the_last_settings_that_worked_are_used_for_a_damaged_file(
    folder: Path, damage: bytes
) -> None:
    cfg = load_config()
    cfg.max_steps = 7
    cfg.extra_fields["όνομα"] = "Ωραία"
    save_config(cfg)
    load_config()
    config_path().write_bytes(damage)

    loaded = load_config()

    assert (loaded.max_steps, loaded.extra_fields["όνομα"]) == (7, "Ωραία")
    assert config_path().read_bytes() == damage  # Reading changes nothing.


@CUT_SHORT
def test_a_save_keeps_the_damaged_file_and_the_other_settings(folder: Path, damage: bytes) -> None:
    cfg = load_config()
    cfg.max_steps = 7
    save_config(cfg)
    load_config()
    config_path().write_bytes(damage)

    with config_transaction() as cfg:
        cfg.extra_fields["another"] = "ναι"

    assert json.loads(config_path().read_text(encoding="utf-8"))["max_steps"] == 7
    assert (folder / "config.unreadable-1.json").read_bytes() == damage


def test_the_copy_follows_the_settings_but_never_one_that_is_refused(folder: Path) -> None:
    folder.mkdir()
    for steps in ("5", "6"):
        config_path().write_text(f'{{"max_steps": {steps}}}', encoding="utf-8")
        assert load_config().max_steps == int(steps)
    config_path().write_text('{"max_steps": "lots"}', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config()
    config_path().write_text("{", encoding="utf-8")
    assert load_config().max_steps == 6


def test_settings_deleted_on_purpose_stay_deleted(folder: Path) -> None:
    cfg = load_config()
    default = cfg.max_steps
    cfg.max_steps = 7
    save_config(cfg)
    load_config()
    config_path().unlink()
    assert load_config().max_steps == default


def test_settings_that_can_be_read_need_no_room_for_their_copy(
    folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder.mkdir()
    config_path().write_text('{"max_steps": 5}', encoding="utf-8")

    def full(*_args: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("alysis_code.atomic_io.os.replace", full)
    assert load_config().max_steps == 5
