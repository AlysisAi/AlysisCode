"""Cloud boot has credentials before ACP has a provider profile. No remote model is used."""

import json

import pytest
from typer.testing import CliRunner

from alysis_code import account_login
from alysis_code import config as config_module
from alysis_code.ai_sources import SourceCatalog
from alysis_code.cli import app
from alysis_code.config import (
    config_path,
    load_config,
    save_config,
)
from alysis_code.ide import stdio_bridge
from alysis_code.profiles import ProfileSpec, add_profile, get_profile, set_active_profile
from tests.test_acp_agent import _Host


@pytest.fixture
def cloud_home(tmp_path, monkeypatch):
    cfg = tmp_path / "engine"
    cfg.mkdir()
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(account_login, "fetch_trial_status", lambda *_a, **_kw: None)

    def fake_models(_key):
        return [
            {
                "model": "fixture-text",
                "label": "Fixture",
                "unavailable": None,
                "plan": {
                    "price_tier": "economy",
                    "microusd_per_million": {"input": 1, "output": 1},
                },
            },
        ]

    monkeypatch.setattr(account_login, "account_model_rows", fake_models)
    keyfile = cfg / "credentials.json"
    keyfile.write_text('{"profile_keys":{"alysis":"synthetic-fixture-only"}}', encoding="utf-8")
    return cfg, keyfile


def test_key_only_status_and_real_acp_session_differ(cloud_home, tmp_path, monkeypatch):
    cfg_dir, keyfile = cloud_home
    kept_bytes = keyfile.read_bytes()
    cli = CliRunner()
    before = json.loads(cli.invoke(app, ["whoami", "--json"]).stdout)
    assert before["authenticated"] is True
    assert before["ai_connected"] is False
    host = _Host(
        tmp_path,
        monkeypatch,
        lambda *_: pytest.fail("No model prompt allowed"),
        source_catalog=SourceCatalog(),
    )
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setattr(stdio_bridge, "load_config", load_config)
    try:
        host.call(
            "initialize",
            {
                "protocolVersion": 1,
                "clientCapabilities": {"_meta": {"alysis": {"aiSources": True}}},
            },
        )
        params = {"cwd": str(host.workspace), "mcpServers": []}
        failed = host.request("session/new", params)
        refusal = host.out.wait_for(lambda message: message.get("id") == failed)["error"]
        assert refusal["code"] == -32010
        assert refusal["data"]["alysis"]["aiSource"] == {"reason": "notConnected", "name": None}
        assert cli.invoke(app, ["prepare-cloud-plan-profile"]).exit_code == 0
        after = json.loads(cli.invoke(app, ["whoami", "--json"]).stdout)
        assert after["authenticated"] is after["ai_connected"] is True
        opened = host.call("session/new", params)
        assert opened["sessionId"]
        assert host.sessions[-1].cfg.model == "fixture-text"
        assert keyfile.read_bytes() == kept_bytes
    finally:
        host.close()


def test_preserves_active_nonplan_and_idempotent_profile(cloud_home):
    cfg = load_config()
    add_profile(
        cfg, ProfileSpec(name="mine", base_url="https://example.test/v1", default_model="m")
    )
    set_active_profile(cfg, "mine")
    cfg.extra_fields["unrelated_owner_setting"] = "χ"
    save_config(cfg)
    cli = CliRunner()
    assert cli.invoke(app, ["prepare-cloud-plan-profile"]).exit_code == 0
    restored = load_config()
    assert restored.extra_fields["active_profile"] == "mine"
    assert restored.extra_fields["unrelated_owner_setting"] == "χ"
    assert get_profile(restored, "mine").default_model == "m"
    assert get_profile(restored, "alysis") is not None
    content, mtime = config_path().read_bytes(), config_path().stat().st_mtime_ns
    assert cli.invoke(app, ["prepare-cloud-plan-profile"]).exit_code == 0
    assert config_path().read_bytes() == content
    assert config_path().stat().st_mtime_ns == mtime


def test_malformed_restore_stays_byte_exact_and_diagnostic_omits_contents(cloud_home):
    _, keyfile = cloud_home
    previous = keyfile.read_bytes()
    config_path().write_bytes(b"malformed-private-file!")
    result = CliRunner().invoke(app, ["prepare-cloud-plan-profile"])
    assert result.exit_code == 1
    assert "The Cloud plan profile could not be prepared." in result.stderr
    assert "malformed-private-file!" not in result.output
    assert config_path().read_bytes() == b"malformed-private-file!"
    assert keyfile.read_bytes() == previous


def test_unwritable_restore_refuses_without_changing_the_active_source(cloud_home, monkeypatch):
    _, keyfile = cloud_home
    original = load_config()
    add_profile(
        original, ProfileSpec(name="mine", base_url="https://example.test/v1", default_model="m")
    )
    set_active_profile(original, "mine")
    save_config(original)
    kept = config_path().read_bytes(), keyfile.read_bytes()

    def refuses(_cfg):
        raise PermissionError("fixture disk is read-only")

    monkeypatch.setattr(config_module, "save_config", refuses)
    result = CliRunner().invoke(app, ["prepare-cloud-plan-profile"])
    assert result.exit_code == 1
    assert "fixture disk is read-only" not in result.output
    assert (config_path().read_bytes(), keyfile.read_bytes()) == kept
