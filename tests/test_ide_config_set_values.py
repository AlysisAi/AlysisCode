"""What ``config.get`` reports for a setting can be saved back with ``config.set``."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from alysis_code.config import _SETTABLE_KEYS, AppConfig, load_config
from alysis_code.ide import management_protocol


@pytest.fixture(autouse=True)
def config_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))


def _request(method: str, **params: Any) -> dict[str, Any]:
    return management_protocol.handle_management_method(
        method, {"workspace_trusted": True, **params}, request_id="settings"
    )


def _value(config: Any, key: str) -> Any:
    for part in key.split("."):
        config = config[part]
    return config


# web_search_enabled is the retired name of web_search_mode and has no value of its own.
# Keys whose name reads like a secret are never saved through the protocol.
_SAVED_HERE = sorted(
    key
    for key in _SETTABLE_KEYS - {"web_search_enabled"}
    if not management_protocol._unsafe_config_set_key(key)
)


@pytest.mark.parametrize("key", _SAVED_HERE)
def test_reported_value_can_be_saved_back(key: str) -> None:
    reported = _value(AppConfig().model_dump(), key)

    _request("config.set", key=key, value=reported)

    assert _value(load_config().model_dump(), key) == reported


@pytest.mark.parametrize(
    ("key", "chosen"),
    [("web_search_model", "gpt-5"), ("llm_reasoning_effort", "high"), ("session_log_dir", "/logs")],
)
def test_null_puts_a_setting_back_to_its_default(key: str, chosen: str) -> None:
    _request("config.set", key=key, value=chosen)
    _request("config.set", key=key, value=None)

    assert _value(load_config().model_dump(), key) is None


def test_trusted_domains_are_saved_from_a_list() -> None:
    _request("config.set", key="web_fetch_trusted_domains", value=["a.example", "b.example"])

    assert load_config().web_fetch_trusted_domains == ["a.example", "b.example"]
