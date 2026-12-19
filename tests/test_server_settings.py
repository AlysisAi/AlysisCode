from __future__ import annotations

from pathlib import Path

import pytest

import alysis_code.server.settings as server_settings_mod
from alysis_code.config import ConfigError
from alysis_code.server.settings import resolve_server_settings


@pytest.fixture(autouse=True)
def _linux_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(server_settings_mod.platform, "system", lambda: "Linux")
    monkeypatch.delenv("ALYSIS_SERVER_WORKER_BACKEND", raising=False)


def test_resolve_server_settings_defaults(tmp_path: Path) -> None:
    settings = resolve_server_settings(host="127.0.0.1", port=7070, data_dir=tmp_path)
    assert settings.default_model is None
    assert settings.default_base_url is None
    assert settings.allow_client_base_url is False
    assert settings.allow_client_model is True


def test_resolve_server_settings_parses_model_and_base_url_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ALYSIS_SERVER_MODEL", "gpt-test")
    monkeypatch.setenv("ALYSIS_SERVER_BASE_URL", "https://api.example.com/v1")
    monkeypatch.setenv("ALYSIS_SERVER_ALLOW_CLIENT_BASE_URL", "yes")
    monkeypatch.setenv("ALYSIS_SERVER_ALLOW_CLIENT_MODEL", "0")

    settings = resolve_server_settings(host="127.0.0.1", port=7070, data_dir=tmp_path)
    assert settings.default_model == "gpt-test"
    assert settings.default_base_url == "https://api.example.com/v1"
    assert settings.allow_client_base_url is True
    assert settings.allow_client_model is False


def test_resolve_server_settings_invalid_base_url_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ALYSIS_SERVER_BASE_URL", "ftp://api.example.com/v1")
    with pytest.raises(ConfigError, match="ALYSIS_SERVER_BASE_URL"):
        resolve_server_settings(host="127.0.0.1", port=7070, data_dir=tmp_path)


def test_resolve_server_settings_invalid_bool_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ALYSIS_SERVER_ALLOW_CLIENT_BASE_URL", "maybe")
    with pytest.raises(ConfigError, match="ALYSIS_SERVER_ALLOW_CLIENT_BASE_URL"):
        resolve_server_settings(host="127.0.0.1", port=7070, data_dir=tmp_path)


@pytest.mark.parametrize("system", ["Darwin", "Windows"])
def test_resolve_server_settings_rejects_non_linux_hosts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    system: str,
) -> None:
    monkeypatch.setattr(server_settings_mod.platform, "system", lambda: system)
    with pytest.raises(ConfigError, match="runs only on Linux"):
        resolve_server_settings(host="127.0.0.1", port=7070, data_dir=tmp_path)


def test_resolve_server_settings_rejects_removed_docker_worker_backend(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("ALYSIS_SERVER_WORKER_BACKEND", "docker")
    with pytest.raises(ConfigError, match="Docker worker backend was removed"):
        resolve_server_settings(host="127.0.0.1", port=7070, data_dir=tmp_path)


def test_resolve_server_settings_default_worker_is_strict_bwrap(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("ALYSIS_SERVER_WORKER_SANDBOX_MODE", raising=False)
    settings = resolve_server_settings(host="127.0.0.1", port=7070, data_dir=tmp_path)
    assert settings.worker_backend == "bwrap"
    assert settings.worker_sandbox_mode == "strict"

    monkeypatch.setenv("ALYSIS_SERVER_WORKER_BACKEND", "bwrap")
    settings = resolve_server_settings(host="127.0.0.1", port=7070, data_dir=tmp_path)
    assert settings.worker_backend == "bwrap"
    assert settings.worker_sandbox_mode == "strict"
