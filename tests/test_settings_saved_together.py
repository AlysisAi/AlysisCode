"""Two windows or processes that save different settings both keep what they saved."""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from alysis_code.cli_impl import config_menu
from alysis_code.cli_impl.commands import profile as profile_commands
from alysis_code.cli_impl.tui.config_flow import ConfigFlow
from alysis_code.config import (
    config_snapshot,
    config_transaction,
    load_config,
    save_config_changes,
    set_config_value,
)
from alysis_code.ide import management_protocol
from alysis_code.profiles import ProfileSpec, add_profile, set_active_profile


@pytest.fixture(autouse=True)
def saved_providers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    with config_transaction() as cfg:
        for name in ("first", "second"):
            add_profile(
                cfg,
                ProfileSpec(name=name, base_url="http://127.0.0.1:9/v1", default_model=f"{name}-m"),
            )
        set_active_profile(cfg, "first")


def _save_elsewhere(key: str, value: str) -> None:
    with config_transaction() as cfg:
        set_config_value(cfg, key, value)


@pytest.mark.parametrize(
    ("step", "method", "params"),
    [
        ("set_config_value", "config.set", {"key": "max_steps", "value": 7}),
        ("add_profile", "profile.add", {"name": "third", "base_url": "http://127.0.0.1:9/v1"}),
        ("remove_profile", "profile.remove", {"name": "second", "yes": True}),
        ("set_active_profile", "profile.use", {"name": "second"}),
        ("rename_profile", "profile.rename", {"old": "second", "new": "renamed"}),
        ("add_profile", "profile.preset", {"preset_key": "ollama", "name": "local"}),
    ],
)
def test_app_request_keeps_a_setting_saved_while_it_runs(
    monkeypatch: pytest.MonkeyPatch, step: str, method: str, params: dict[str, Any]
) -> None:
    change = getattr(management_protocol, step)
    other: list[threading.Thread] = []

    def change_while_another_process_saves(*args: Any, **kwargs: Any) -> Any:
        thread = threading.Thread(target=_save_elsewhere, args=("reply_language", "Greek"))
        other.append(thread)
        thread.start()
        # Long enough for the other save to finish when nothing makes it wait its turn.
        thread.join(0.5)
        return change(*args, **kwargs)

    monkeypatch.setattr(management_protocol, step, change_while_another_process_saves)
    before = config_snapshot(load_config())
    management_protocol.handle_management_method(
        method, {**params, "workspace_trusted": True}, request_id="save"
    )
    other[0].join(10)

    after = config_snapshot(load_config())
    assert after.pop("reply_language") == "Greek"
    before.pop("reply_language")
    assert after != before  # The request's own change is saved too.


def _open_tui_menu() -> tuple[Any, Any]:
    flow = ConfigFlow()

    def save() -> None:
        flow.perform_save()
        assert flow._save_outcome == ("saved", "")

    return flow.state, save


def _open_classic_menu() -> tuple[Any, Any]:
    cfg = load_config()
    opened = config_snapshot(cfg)
    state = config_menu.ConfigMenuState.from_cfg(cfg)

    def save() -> None:
        result = config_menu._save_and_exit(
            state, cfg, SimpleNamespace(print=lambda *_a, **_k: None), opened=opened
        )
        assert result.saved

    return state, save


@pytest.mark.parametrize("open_menu", [_open_tui_menu, _open_classic_menu])
def test_config_menu_keeps_what_the_app_saved_while_it_was_open(open_menu: Any) -> None:
    state, save = open_menu()
    profile_commands.select_api_profile_model(
        "second", "chosen-in-app", api_key_resolver=lambda *_a, **_k: SimpleNamespace(key="k")
    )
    _save_elsewhere("reply_language", "Greek")

    state.set_field("max_steps", "77")
    save()

    cfg = load_config()
    assert cfg.max_steps == 77
    assert cfg.reply_language == "Greek"
    assert (cfg.extra_fields["active_profile"], cfg.model) == ("second", "chosen-in-app")


def test_second_save_from_one_menu_writes_only_the_new_edit() -> None:
    state, save = _open_tui_menu()
    state.set_field("max_steps", "77")
    save()
    _save_elsewhere("max_steps", "99")
    state.set_field("llm_timeout_s", "61")
    save()

    cfg = load_config()
    assert (cfg.max_steps, cfg.llm_timeout_s) == (99, 61.0)


def test_removed_and_added_keys_are_saved_as_changes() -> None:
    _save_elsewhere("role_models.coding", "a")
    cfg = load_config()
    opened = config_snapshot(cfg)
    _save_elsewhere("role_models.review", "b")
    set_config_value(cfg, "role_models.coding", "")
    set_config_value(cfg, "role_models.planner", "c")

    save_config_changes(cfg, since=opened)

    assert load_config().extra_fields["role_models"] == {"review": "b", "planner": "c"}
