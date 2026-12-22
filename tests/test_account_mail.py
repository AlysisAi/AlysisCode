"""The owls' mail service, as the desktop app's owls read it."""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from alysis_code import alysis_cloud

ACCOUNT_KEY = "slk_account_key_for_tests_0123456789"


@pytest.fixture(autouse=True)
def hosted(monkeypatch, tmp_path):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("ALYSIS_OWL_MAIL_URL", raising=False)


def run(monkeypatch, keys, *args):
    from alysis_code import account_login
    from alysis_code.cli_impl.commands.root import app

    monkeypatch.setattr(account_login, "load_persisted_profile_keys", lambda: keys)
    return CliRunner().invoke(app, ["account-mail", *args])


def test_the_mail_service_is_alysis_unless_named(monkeypatch):
    assert alysis_cloud.owl_mail_url() == alysis_cloud.DEFAULT_OWL_MAIL_URL
    monkeypatch.setenv("ALYSIS_OWL_MAIL_URL", "https://cloud.example.invalid/account/mail/v1/")
    assert alysis_cloud.owl_mail_url() == "https://cloud.example.invalid/account/mail/v1"
    monkeypatch.setenv("ALYSIS_OWL_MAIL_URL", "http://cloud.example.invalid/account/mail/v1")
    with pytest.raises(alysis_cloud.AlysisCloudConfigError):
        alysis_cloud.owl_mail_url()


@pytest.mark.parametrize("key", [ACCOUNT_KEY, "slk_cloud_cs0123_server_key"])
def test_a_signed_in_account_names_its_mail_service_and_key(monkeypatch, key):
    from alysis_code import alysis_cloud as cloud

    result = run(monkeypatch, {cloud.PROFILE_KEY: key}, "--json")
    assert result.exit_code == 0
    assert json.loads(result.stdout) == {
        "ok": True,
        "api_base": cloud.DEFAULT_OWL_MAIL_URL,
        "key": key,
    }


@pytest.mark.parametrize("keys", [{}, {"alysis": "sk-not-an-account-key"}])
def test_a_signed_out_account_names_nothing(monkeypatch, keys):
    result = run(monkeypatch, keys, "--json")
    assert result.exit_code == 1
    assert json.loads(result.stdout) == {"ok": False, "error": "signed_out"}
    assert "sk-" not in result.stdout
