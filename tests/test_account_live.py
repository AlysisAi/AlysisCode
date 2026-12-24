"""The Alysis account's Live voice service, as the desktop app's owl calls read it."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from alysis_code import alysis_cloud

CLOUD = "https://backend.example.invalid/functions/v1"
GATEWAY = f"{CLOUD}/llm/v1"
ACCOUNT_KEY = "slk_account_key_for_tests_0123456789"


@pytest.fixture(autouse=True)
def hosted(monkeypatch, tmp_path):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ALYSIS_CLOUD_API_URL", CLOUD)
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", GATEWAY)


def run(monkeypatch, keys, *args):
    from alysis_code import account_login
    from alysis_code.cli_impl.commands.root import app

    monkeypatch.setattr(account_login, "load_persisted_profile_keys", lambda: keys)
    return CliRunner().invoke(app, ["account-live", *args])


def test_the_live_service_sits_beside_the_gateway(monkeypatch):
    assert alysis_cloud.live_base_url() == f"{CLOUD}/live/v1"
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", "https://other.example.invalid/functions/v1/llm/v1/")
    assert alysis_cloud.live_base_url() == "https://other.example.invalid/functions/v1/live/v1"
    monkeypatch.setenv("ALYSIS_GATEWAY_URL", "https://gateway.example.invalid/v1")
    assert alysis_cloud.live_base_url() == f"{CLOUD}/live/v1"


def test_a_signed_in_account_names_its_service_and_key(monkeypatch):
    from alysis_code import alysis_cloud as cloud

    result = run(monkeypatch, {cloud.PROFILE_KEY: ACCOUNT_KEY}, "--json")
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "ok": True,
        "api_base": f"{CLOUD}/live/v1",
        "key": ACCOUNT_KEY,
    }


@pytest.mark.parametrize("keys", [{}, {"alysis": "sk-not-an-account-key"}])
def test_a_signed_out_account_names_nothing(monkeypatch, keys):
    result = run(monkeypatch, keys, "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"ok": False, "error": "signed_out"}
    assert "sk-" not in result.stdout


def test_without_json_the_key_is_never_printed(monkeypatch):
    from alysis_code import alysis_cloud as cloud

    result = run(monkeypatch, {cloud.PROFILE_KEY: ACCOUNT_KEY})
    assert result.exit_code == 0
    assert ACCOUNT_KEY not in result.stdout
    assert "/live/v1" in result.stdout
