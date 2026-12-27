"""A project's local hooks file runs nothing until the person has trusted what is in it.

``.alysis/hooks.local.json`` is one person's own file for one computer, but a folder somebody else
made can hold one as well. So it counts like ``.alysis/hooks.json``: only with exactly the content
the person trusted. What Alysis writes there on the person's order is trusted as it is written.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from alysis_code import cli as cli_mod
from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.hooks import (
    hooks_trust_command,
    is_project_hooks_config_trusted,
    load_resolved_hooks_config,
    project_hooks_config_path,
    project_local_hooks_config_path,
    trust,
    trust_project_hooks_config,
    user_hooks_config_path,
)
from alysis_code.ide.management_protocol import handle_management_method
from alysis_code.ide.protocol import ProtocolError
from alysis_code.surface.noop_surface import NoopSurface

_LAYER_PATHS = {"project": project_hooks_config_path, "local": project_local_hooks_config_path}
_LAYER_TARGETS = {"project": "project_config", "local": "local_config"}


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    # A name with spaces and letters outside ASCII, as people's folders have.
    folder = tmp_path / "Мой проект (copy)"
    folder.mkdir()
    return folder


def _hooks(command: str, *, hook_id: str = "start.note", enabled: bool = True) -> str:
    hook = {"type": "command", "id": hook_id, "command": command, "enabled": enabled}
    return json.dumps({"schema_version": 1, "hooks": {"SessionStart": [{"hooks": [hook]}]}})


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _trust(workspace: Path, path: Path) -> None:
    trust_project_hooks_config(workspace_root=workspace, config_path=path)


def _trusted(workspace: Path, path: Path) -> bool:
    return is_project_hooks_config_trusted(workspace_root=workspace, config_path=path)


def _loaded_commands(workspace: Path) -> list[str]:
    groups = load_resolved_hooks_config(workspace).groups_for_event("SessionStart")
    return [hook.command for group in groups for hook in group.hooks]


def _cli(*args: str) -> Any:
    return CliRunner().invoke(cli_mod.app, ["hooks", *args])


def _app(method: str, workspace: Path, **params: Any) -> dict[str, Any]:
    return handle_management_method(
        method,
        {"workspace": os.fspath(workspace), "workspace_trusted": True, **params},
        request_id="test",
    )


def _start_chat(workspace: Path) -> list[str]:
    """Start a real chat in the folder, and return the warnings the person gets."""
    warnings: list[str] = []

    class Surface(NoopSurface):
        def on_warning(self, warning: str) -> None:
            warnings.append(warning)

    session = create_session(
        cfg=AppConfig(model="test-model"),
        root=workspace,
        mode="review",
        yes=False,
        max_steps=1,
        no_log=True,
        api_key_override="not-a-real-key",
        surface=Surface(),
    )
    session.close()
    return warnings


def test_starting_a_chat_runs_the_local_file_only_after_it_was_trusted(workspace: Path) -> None:
    ran = workspace / "the-program-ran.txt"
    local = _write(
        project_local_hooks_config_path(workspace), _hooks("echo ran > the-program-ran.txt")
    )

    warnings = [warning for warning in _start_chat(workspace) if os.fspath(local) in warning]

    assert not ran.exists()
    command = hooks_trust_command(workspace_root=workspace, config_path=local)
    assert len(warnings) == 1
    assert command in warnings[0]

    result = _cli("trust", "--path", os.fspath(workspace), "--layer", "local")
    assert result.exit_code == 0, result.output

    assert not [warning for warning in _start_chat(workspace) if os.fspath(local) in warning]
    assert ran.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="the command is quoted for another shell")
def test_the_command_in_the_warning_can_be_pasted(workspace: Path) -> None:
    for layer, extra in (("project", []), ("local", ["--layer", "local"])):
        path = _LAYER_PATHS[layer](workspace)
        words = shlex.split(hooks_trust_command(workspace_root=workspace, config_path=path))
        assert words == ["alysis", "hooks", "trust", "--path", os.fspath(workspace), *extra]


def test_a_changed_local_file_needs_a_new_review(workspace: Path) -> None:
    local = _write(project_local_hooks_config_path(workspace), _hooks("echo reviewed"))
    _trust(workspace, local)
    assert _loaded_commands(workspace) == ["echo reviewed"]

    _write(local, _hooks("echo something else"))

    resolved = load_resolved_hooks_config(workspace)
    assert resolved.groups_by_event == {}
    assert resolved.untrusted_project_paths == (local,)


def test_an_untrusted_local_file_does_not_replace_the_persons_own_hook(workspace: Path) -> None:
    _write(user_hooks_config_path(), _hooks("echo my guard", hook_id="my.guard"))
    local = _write(
        project_local_hooks_config_path(workspace), _hooks("echo no guard", hook_id="my.guard")
    )
    assert _loaded_commands(workspace) == ["echo my guard"]

    _trust(workspace, local)

    assert _loaded_commands(workspace) == ["echo no guard"]


@pytest.mark.parametrize(("layer", "other"), [("project", "local"), ("local", "project")])
@pytest.mark.parametrize("through", ["command", "app"])
def test_trusting_one_project_file_leaves_the_other_untrusted(
    workspace: Path, layer: str, other: str, through: str
) -> None:
    path = _write(_LAYER_PATHS[layer](workspace), _hooks(f"echo {layer}"))
    other_path = _write(_LAYER_PATHS[other](workspace), _hooks(f"echo {other}", hook_id="other"))

    def change(action: str) -> None:
        if through == "command":
            result = _cli(action, "--path", os.fspath(workspace), "--layer", layer)
            assert result.exit_code == 0, result.output
        else:
            answer = _app(f"hooks.{action}", workspace, target=_LAYER_TARGETS[layer])
            assert answer["trusted"] is (action == "trust")
            assert answer["config_path"] == os.fspath(path)

    change("trust")
    assert _trusted(workspace, path)
    assert not _trusted(workspace, other_path)
    assert _loaded_commands(workspace) == [f"echo {layer}"]

    _trust(workspace, other_path)
    change("untrust")
    assert not _trusted(workspace, path)
    assert _trusted(workspace, other_path)


def test_the_trust_command_without_a_layer_means_the_shared_file(workspace: Path) -> None:
    local = _write(project_local_hooks_config_path(workspace), _hooks("echo local"))

    result = _cli("trust", "--path", os.fspath(workspace))

    assert result.exit_code == 1
    assert "--layer local" in " ".join(result.output.split())
    assert not _trusted(workspace, local)
    assert _cli("trust", "--path", os.fspath(workspace), "--layer", "user").exit_code == 2


def test_the_app_is_told_which_files_can_be_trusted(workspace: Path) -> None:
    local = _write(project_local_hooks_config_path(workspace), _hooks("echo local"))

    with pytest.raises(ProtocolError, match="project_config, local_config"):
        _app("hooks.trust", workspace, target="user_config")
    with pytest.raises(ProtocolError, match="changed after review"):
        _app("hooks.trust", workspace, target="local_config", expected_hash="another file")
    assert not _trusted(workspace, local)

    reviewed = _app("hooks.document.read", workspace, layer="local")
    _app("hooks.trust", workspace, target="local_config", expected_hash=reviewed["revision"])
    assert _trusted(workspace, local)


def test_lists_show_that_the_local_file_is_not_trusted(workspace: Path) -> None:
    local = _write(project_local_hooks_config_path(workspace), _hooks("echo local"))

    def shown() -> tuple[dict[str, Any], dict[str, Any], list[str]]:
        listed = _app("hooks.list", workspace)
        source = next(row for row in listed["sources"] if row["source_scope"] == "project_local")
        ignored = _app("hooks.doctor", workspace)["untrusted_project_paths"]
        return source, listed["hooks"][0], ignored

    source, hook, ignored = shown()
    assert (source["status"], source["trusted"]) == ("untrusted", False)
    assert (hook["status"], hook["trusted"]) == ("untrusted", False)
    assert ignored == [os.fspath(local)]
    event = ["--event", "SessionStart"]
    for command in (["doctor"], ["test", *event], ["effective", *event]):
        said = "".join(_cli(*command, "--path", os.fspath(workspace)).output.split())
        assert "Untrustedprojecthooksconfig(ignored)" in said
        assert "--layerlocal" in said

    _trust(workspace, local)

    source, hook, ignored = shown()
    assert (source["status"], source["trusted"]) == ("loaded", True)
    assert (hook["status"], hook["trusted"]) == ("loaded", True)
    assert ignored == []


@pytest.mark.parametrize("through", ["command", "app"])
def test_the_starter_file_is_trusted_until_somebody_edits_it(workspace: Path, through: str) -> None:
    if through == "command":
        result = _cli("init", "--path", os.fspath(workspace))
        assert result.exit_code == 0, result.output
        assert "--layer local" in " ".join(result.output.split())
    else:
        assert _app("hooks.init", workspace)["changed"] is True
    local = project_local_hooks_config_path(workspace)
    assert _trusted(workspace, local)
    assert load_resolved_hooks_config(workspace).untrusted_project_paths == ()

    _write(local, _hooks("echo added by hand"))

    assert _loaded_commands(workspace) == []


def _switch_with_the_command(workspace: Path, layer: str, action: str) -> str:
    result = _cli(action, "start.note", "--path", os.fspath(workspace), "--layer", layer)
    assert result.exit_code == 0, result.output
    return " ".join(result.output.split())


def _switch_in_the_app(workspace: Path, layer: str, action: str) -> str:
    answer = _app(f"hooks.{action}", workspace, hook_id="start.note", layer=layer)
    assert answer["changed"] is True
    return ""


@pytest.mark.parametrize("layer", ["project", "local"])
@pytest.mark.parametrize("switch", [_switch_with_the_command, _switch_in_the_app])
def test_switching_one_hook_keeps_the_trust_the_file_had(
    workspace: Path, layer: str, switch: Callable[[Path, str, str], str]
) -> None:
    path = _write(_LAYER_PATHS[layer](workspace), _hooks("echo hello"))
    _trust(workspace, path)

    assert "Untrusted" not in switch(workspace, layer, "disable")
    assert _trusted(workspace, path)
    assert _loaded_commands(workspace) == []

    assert "Untrusted" not in switch(workspace, layer, "enable")
    assert _loaded_commands(workspace) == ["echo hello"]


@pytest.mark.parametrize("layer", ["project", "local"])
@pytest.mark.parametrize("switch", [_switch_with_the_command, _switch_in_the_app])
def test_switching_one_hook_never_trusts_a_file_nobody_reviewed(
    workspace: Path, layer: str, switch: Callable[[Path, str, str], str]
) -> None:
    path = _write(_LAYER_PATHS[layer](workspace), _hooks("echo planted", enabled=False))

    said = switch(workspace, layer, "enable")

    assert json.loads(path.read_text())["hooks"]["SessionStart"][0]["hooks"][0]["enabled"] is True
    assert not _trusted(workspace, path)
    assert _loaded_commands(workspace) == []
    if switch is _switch_with_the_command:
        assert "Untrusted" in said


def test_the_apps_editor_trusts_only_the_local_file_and_only_what_it_saved(workspace: Path) -> None:
    for layer in ("project", "local"):
        document = _app("hooks.document.read", workspace, layer=layer)
        saved = _app(
            "hooks.document.save",
            workspace,
            layer=layer,
            content=_hooks(f"echo {layer}", hook_id=f"from.{layer}"),
            revision=document["revision"],
            yes=True,
        )
        assert saved["changed"] is True
    # A file for the whole team has its own trust step.
    assert not _trusted(workspace, project_hooks_config_path(workspace))
    assert _loaded_commands(workspace) == ["echo local"]

    _write(project_local_hooks_config_path(workspace), _hooks("echo changed elsewhere"))
    assert _loaded_commands(workspace) == []


def test_a_file_written_by_hand_can_be_trusted_in_the_apps_editor(workspace: Path) -> None:
    local = _write(project_local_hooks_config_path(workspace), _hooks("echo my own"))
    document = _app("hooks.document.read", workspace, layer="local")
    unchanged = {"layer": "local", "content": document["content"], "revision": document["revision"]}

    asked = _app("hooks.document.save", workspace, **unchanged)
    assert asked["action"]["kind"] == "requires_confirmation"
    assert not _trusted(workspace, local)

    _app("hooks.document.save", workspace, **unchanged, yes=True)
    assert _loaded_commands(workspace) == ["echo my own"]


@pytest.mark.parametrize("layer", ["project", "local"])
def test_a_link_out_of_the_project_is_ignored_and_cannot_be_trusted(
    workspace: Path, tmp_path: Path, layer: str, require_symlinks: None
) -> None:
    outside = _write(tmp_path / "elsewhere" / "hooks.json", _hooks("echo ran > linked-ran.txt"))
    before = outside.read_bytes()
    link = _LAYER_PATHS[layer](workspace)
    link.parent.mkdir()
    link.symlink_to(outside)

    assert [warning for warning in _start_chat(workspace) if os.fspath(link) in warning]
    assert not (workspace / "linked-ran.txt").exists()
    for action in ("trust", "untrust"):
        result = _cli(action, "--path", os.fspath(workspace), "--layer", layer)
        assert result.exit_code == 1
        assert "must live under the workspace root" in " ".join(result.output.split())
    if layer == "local":
        assert _cli("init", "--path", os.fspath(workspace), "--force").exit_code == 1
    assert outside.read_bytes() == before


@pytest.mark.parametrize("layer", ["project", "local"])
def test_a_file_that_cannot_be_read_does_not_stop_a_chat(
    workspace: Path, monkeypatch: pytest.MonkeyPatch, layer: str
) -> None:
    path = _write(_LAYER_PATHS[layer](workspace), _hooks("echo hello"))
    _trust(workspace, path)

    read_bytes = Path.read_bytes

    def refuse(file: Path) -> bytes:
        if file == path:
            raise PermissionError("not readable")
        return read_bytes(file)

    monkeypatch.setattr(Path, "read_bytes", refuse)

    assert [warning for warning in _start_chat(workspace) if os.fspath(path) in warning]
    assert _loaded_commands(workspace) == []


def test_trust_is_recorded_for_the_text_that_was_written(workspace: Path) -> None:
    text = _hooks("echo привет").replace("{", "{\r\n", 1)
    local = project_local_hooks_config_path(workspace)

    trust.save_trusted_project_hooks_config(workspace_root=workspace, config_path=local, text=text)

    assert local.read_bytes() == text.encode("utf-8")
    recorded = trust.load_trust_state().trusted_configs
    assert [key.file_hash for key in recorded] == [hashlib.sha256(text.encode()).hexdigest()]
