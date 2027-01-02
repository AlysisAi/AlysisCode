"""In a chat, the permission mode a person picks decides what commands may touch.

The table is the desktop app's (``applyPermissionEnvironment``): the same mode has to mean
the same thing in both, whatever is saved in the config and however the chat got there.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import alysis_code.cli  # noqa: F401 - binds the chat helpers the way the CLI does
from alysis_code.cli_impl.commands import cli_common
from alysis_code.cli_impl.commands.welcome import _rebuild_session_tools_for_mode
from alysis_code.config import AppConfig, ConfigError, clone_cfg, load_config, save_config
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.sandbox_runner import DisabledShellRunner
from alysis_code.sandbox_settings import (
    cfg_for_permission_mode,
    permission_mode_of,
    resolve_shell_sandbox_settings,
)
from alysis_code.surface.noop_surface import NoopSurface
from alysis_code.verify_gate import resolve_verify_sandbox_mode

MODES = ("readonly", "review", "auto", "fullaccess")
APP_POLICY = {
    "readonly": ("strict", "read-only", "ask"),
    "review": ("strict", "workspace-write", "ask"),
    "auto": ("strict", "workspace-write", "ask"),
    "fullaccess": ("off", "workspace-write", "refuse"),
}


@pytest.fixture(autouse=True)
def _no_environment_policy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("MODE", "FILESYSTEM_ACCESS", "FALLBACK", "NETWORK", "BACKEND"):
        monkeypatch.delenv(f"ALYSIS_SHELL_SANDBOX_{name}", raising=False)
    monkeypatch.delenv("ALYSIS_VERIFY_SANDBOX_MODE", raising=False)
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))


def _cfg(**shell: object) -> AppConfig:
    cfg = AppConfig(model="any-model", base_url="http://127.0.0.1:9/v1")
    if shell:
        cfg.extra_fields = {"shell_sandbox": dict(shell)}
        if "mode" in shell:
            cfg.extra_fields["verify_sandbox"] = {"mode": shell["mode"]}
    return cfg


def _policy(cfg: AppConfig) -> tuple[str, str, str]:
    settings = resolve_shell_sandbox_settings(cfg)
    assert resolve_verify_sandbox_mode(cfg) == settings.mode, "checks and commands differ"
    return settings.mode, settings.filesystem_access, settings.unavailable_fallback


@pytest.mark.parametrize("saved", [None, "strict", "warn", "off"])
@pytest.mark.parametrize("mode", MODES)
def test_the_mode_decides_whatever_the_config_says(mode: str, saved: str | None) -> None:
    cfg = _cfg(**({"mode": saved} if saved else {}))
    assert _policy(cfg_for_permission_mode(cfg, mode)) == APP_POLICY[mode]


@pytest.mark.parametrize("saved", ["strict", "warn", "off"])
def test_a_configuration_no_mode_decides_for_is_unchanged(saved: str) -> None:
    assert _policy(_cfg(mode=saved)) == (saved, "workspace-write", "refuse")


def test_full_access_can_keep_the_sandbox() -> None:
    cfg = _cfg(strict_under_full_access=True)
    assert _policy(cfg_for_permission_mode(cfg, "fullaccess")) == (
        "strict",
        "workspace-write",
        "refuse",
    )
    assert _policy(cfg_for_permission_mode(cfg, "auto")) == APP_POLICY["auto"]


def test_saved_limits_stricter_than_the_mode_stay() -> None:
    cfg = _cfg(filesystem_access="read-only", unavailable_fallback="refuse", network="off")
    assert _policy(cfg_for_permission_mode(cfg, "auto")) == ("strict", "read-only", "refuse")


def test_the_environment_of_this_process_still_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "strict")
    cfg = cfg_for_permission_mode(_cfg(), "fullaccess")
    assert resolve_shell_sandbox_settings(cfg).mode == "strict"


@pytest.mark.parametrize("environment", MODES)
@pytest.mark.parametrize("mode", MODES)
def test_a_mode_chosen_while_the_process_runs_bounds_its_environment(
    monkeypatch: pytest.MonkeyPatch, mode: str, environment: str
) -> None:
    """The app sets the environment for the mode a reply starts in."""
    sandbox, access, fallback = APP_POLICY[environment]
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", sandbox)
    monkeypatch.setenv("ALYSIS_VERIFY_SANDBOX_MODE", sandbox)
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_FILESYSTEM_ACCESS", access)
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_FALLBACK", fallback)
    cfg = cfg_for_permission_mode(_cfg(), mode, over_environment=True)
    chosen = APP_POLICY[mode]
    assert _policy(cfg) == (
        "strict" if "strict" in (sandbox, chosen[0]) else "off",
        "read-only" if "read-only" in (access, chosen[1]) else "workspace-write",
        chosen[2],
    )
    refuses = cfg_for_permission_mode(
        _cfg(unavailable_fallback="refuse"), mode, over_environment=True
    )
    assert _policy(refuses)[2] == "refuse"


def test_an_unknown_mode_is_refused() -> None:
    with pytest.raises(ConfigError):
        cfg_for_permission_mode(_cfg(), "everything")


def test_the_mode_of_one_chat_is_never_saved() -> None:
    cfg = cfg_for_permission_mode(_cfg(), "fullaccess")
    assert permission_mode_of(clone_cfg(cfg)) == "fullaccess", "a subagent's copy keeps it"
    save_config(cfg)
    reloaded = load_config()
    assert permission_mode_of(reloaded) is None
    assert resolve_shell_sandbox_settings(reloaded).mode == "strict"


class _Surface(NoopSurface):
    pass


def _chat(root: Path, mode: str, *, cfg: AppConfig | None = None, **kwargs: object):
    return cli_common.create_session(
        **{
            "cfg": cfg or _cfg(),
            "root": root,
            "mode": mode,
            "yes": False,
            "max_steps": 3,
            "no_log": True,
            "api_key_override": "x",
            "surface": _Surface(),
            "runtime_kind": RuntimeKind.INTERACTIVE_CHAT,
            "subagents_enabled": False,
            **kwargs,
        }
    )


def _switch(session, mode: str) -> None:
    _rebuild_session_tools_for_mode(session=session, mode=mode)
    session.mode = mode


def _running_under(session) -> tuple[str, str, str]:
    """The policy of every part of the session that can start a command."""

    held = [
        session.command_sandbox_settings,
        session.terminal_manager._settings,
        session.durable_service_manager.settings,
        resolve_shell_sandbox_settings(session.cfg),
    ]
    if session.mode != "readonly":
        held.append(session.shell_runner.execution_settings)
        held.append(session.terminal_manager._runner.execution_settings)
    policies = {(s.mode, s.filesystem_access, s.unavailable_fallback) for s in held}
    assert len(policies) == 1, f"parts of one session disagree: {policies}"
    return policies.pop()


@pytest.mark.parametrize("saved", [None, "off"])
@pytest.mark.parametrize("start", MODES)
def test_every_switch_moves_the_whole_session(
    tmp_path: Path, start: str, saved: str | None
) -> None:
    session = _chat(tmp_path, start, cfg=_cfg(**({"mode": saved} if saved else {})))
    try:
        assert _running_under(session) == APP_POLICY[start]
        for mode in (*MODES, *reversed(MODES), start):
            _switch(session, mode)
            assert _running_under(session) == APP_POLICY[mode]
            disabled = isinstance(session.shell_runner, DisabledShellRunner)
            assert disabled == (mode == "readonly")
            assert ("shell_run" in session.tools) == (mode != "readonly")
    finally:
        session.close()


def test_a_failed_switch_leaves_the_chat_as_it_was(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _chat(tmp_path, "auto")
    try:
        before = (session.cfg, session.shell_runner, session.tools, _running_under(session))

        def _broken(**_kwargs: object):
            raise RuntimeError("tools could not be built")

        monkeypatch.setitem(_rebuild_session_tools_for_mode.__globals__, "build_tools", _broken)
        with pytest.raises(RuntimeError):
            _switch(session, "fullaccess")
        assert session.mode == "auto"
        after = (session.cfg, session.shell_runner, session.tools, _running_under(session))
        assert after == before
    finally:
        session.close()


def test_background_services_keep_working_after_a_switch(tmp_path: Path) -> None:
    session = _chat(tmp_path, "review")
    try:
        _switch(session, "auto")
        # Without its manager the tool raises "unavailable in this session" for any id.
        assert session.tools["shell_service_status"].run({"service_id": "missing"})
    finally:
        session.close()


def test_a_chat_nobody_can_answer_keeps_the_configured_sandbox(tmp_path: Path) -> None:
    session = _chat(tmp_path, "fullaccess", non_interactive=True)
    try:
        assert permission_mode_of(session.cfg) is None
        assert _running_under(session) == ("strict", "workspace-write", "refuse")
    finally:
        session.close()


def test_leaving_read_only_restores_commands_where_the_mode_does_not_decide(
    tmp_path: Path,
) -> None:
    """The IDE bridge and ACP sessions switch modes through the same rebuild."""

    session = _chat(tmp_path, "readonly", non_interactive=True)
    try:
        captured = session.command_sandbox_settings
        _switch(session, "auto")
        assert not isinstance(session.shell_runner, DisabledShellRunner)
        assert session.shell_runner.execution_settings == captured
    finally:
        session.close()
