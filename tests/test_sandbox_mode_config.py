from __future__ import annotations

import pytest

from alysis_code.cli_impl.config_menu import ConfigMenuState
from alysis_code.config import AppConfig
from alysis_code.sandbox_settings import (
    apply_sandbox_mode_to_config,
    cfg_for_permission_mode,
    normalize_sandbox_mode,
    resolve_shell_sandbox_settings,
)
from alysis_code.verify_gate import resolve_verify_sandbox_mode


@pytest.fixture(autouse=True)
def _clear_sandbox_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ALYSIS_SHELL_SANDBOX_MODE", raising=False)
    monkeypatch.delenv("ALYSIS_VERIFY_SANDBOX_MODE", raising=False)


def test_normalize_sandbox_mode() -> None:
    assert normalize_sandbox_mode("OFF") == "off"
    assert normalize_sandbox_mode("Strict") == "strict"
    assert normalize_sandbox_mode("warn") == "warn"
    assert normalize_sandbox_mode("bogus") == "strict"
    assert normalize_sandbox_mode("") == "strict"
    assert normalize_sandbox_mode(None) == "strict"


def test_the_sandbox_is_strict_when_nothing_is_saved() -> None:
    assert resolve_shell_sandbox_settings(AppConfig(model="m")).mode == "strict"


def test_apply_sandbox_mode_updates_both_sections_and_runtime_resolution() -> None:
    cfg = AppConfig(model="m")
    apply_sandbox_mode_to_config(cfg, "off")
    # Both gates must be written together; the verify gate resolves its mode
    # independently of the shell sandbox.
    assert cfg.extra_fields["shell_sandbox"]["mode"] == "off"
    assert cfg.extra_fields["verify_sandbox"]["mode"] == "off"
    assert resolve_shell_sandbox_settings(cfg).mode == "off"
    assert resolve_verify_sandbox_mode(cfg) == "off"


def test_apply_sandbox_mode_preserves_other_shell_sandbox_keys() -> None:
    cfg = AppConfig(model="m")
    cfg.extra_fields = {"shell_sandbox": {"backend": "bwrap"}}
    apply_sandbox_mode_to_config(cfg, "warn")
    assert cfg.extra_fields["shell_sandbox"]["backend"] == "bwrap"
    assert cfg.extra_fields["shell_sandbox"]["mode"] == "warn"
    assert cfg.extra_fields["verify_sandbox"]["mode"] == "warn"


def test_apply_sandbox_mode_normalizes_invalid_input() -> None:
    cfg = AppConfig(model="m")
    apply_sandbox_mode_to_config(cfg, "nonsense")
    assert cfg.extra_fields["shell_sandbox"]["mode"] == "strict"


def test_config_menu_can_keep_the_sandbox_on_in_full_access() -> None:
    cfg = AppConfig(model="m")
    cfg.extra_fields = {"shell_sandbox": {"backend": "bwrap"}}
    state = ConfigMenuState.from_cfg(cfg)
    assert state.fields["sandbox_in_full_access"] == "off"

    state.fields["sandbox_in_full_access"] = "on"
    assert state.dirty

    result = state.commit_to(cfg)
    assert result.saved
    assert result.changes.get("sandbox_in_full_access") == "on"
    assert cfg.extra_fields["shell_sandbox"] == {
        "backend": "bwrap",
        "strict_under_full_access": True,
    }
    assert resolve_shell_sandbox_settings(cfg_for_permission_mode(cfg, "fullaccess")).mode == (
        "strict"
    )


def test_config_menu_leaves_saved_sandbox_settings_alone() -> None:
    cfg = AppConfig(model="m")
    apply_sandbox_mode_to_config(cfg, "off")
    before = {name: dict(section) for name, section in cfg.extra_fields.items()}

    result = ConfigMenuState.from_cfg(cfg).commit_to(cfg)

    assert "sandbox_in_full_access" not in result.changes
    assert {name: cfg.extra_fields[name] for name in before} == before
