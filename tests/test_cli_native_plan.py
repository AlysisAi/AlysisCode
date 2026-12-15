"""Standalone CLI plan discovery, using an in-memory account and no provider requests."""

import io
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from alysis_code import account_login, cli
from alysis_code.agent.session import AgentSession
from alysis_code.cli_impl.chat import loop
from alysis_code.cli_impl.commands import cli_common
from alysis_code.surface.noop_surface import NoopSurface
from tests.test_owl_plan_limits import config


@pytest.fixture
def account(monkeypatch, tmp_path):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("ALYSIS_GATEWAY_URL", raising=False)
    monkeypatch.setattr(
        "alysis_code.config.resolve_api_key",
        lambda cfg: SimpleNamespace(key="fixture", source="fixture"),
    )
    reads = []
    paid = {
        "max_output_tokens": 1_000_000,
        "models": [
            {"model": "gemini-4-neon", "max_output_tokens": 1_000_000},
            {"model": "gemini-4-hydrogen", "max_output_tokens": 120_000},
        ],
    }

    def fetch(cfg, *, key):
        reads.append(True)
        return SimpleNamespace(billing={"paid": paid}) if paid else None

    monkeypatch.setattr(account_login, "fetch_trial_status", fetch)
    return reads, paid


def _chat(tmp_path, model, source="startup"):
    cfg = config(model, effort="high")
    cfg.skills_enabled = False
    return cli_common.create_session(
        cfg=cfg,
        root=tmp_path,
        mode="readonly",
        yes=True,
        max_steps=2,
        no_log=True,
        api_key_override="fixture",
        subagents_enabled=False,
        session_source=source,
        surface=NoopSurface(),
    )


def test_standalone_chat_checks_the_account_once_across_model_changes(
    tmp_path, account, monkeypatch
):
    reads, paid = account
    for hook in (
        "_rebuild_session_tools_for_mode",
        "refresh_session_environment_context_message",
        "_refresh_chat_hud_context_cache",
    ):
        monkeypatch.setattr(loop, hook, lambda *args, **kwargs: None, raising=False)
    session = _chat(tmp_path, "gemini-4-carbon")
    try:
        assert reads == []
        for model, output in (
            ("gemini-4-neon", 1_000_000),
            ("gemini-4-hydrogen", 120_000),
            ("gemini-4-neon", 1_000_000),
        ):
            loop._apply_config_menu_changes_to_session(session=session, cfg=config(model))
            for client in (session.client, session.conversation_compactor.compactor_client):
                assert client.route_identity.protocol == "gemini_generate_content"
                assert client._plan_output_limit == (model, output)
            assert session.model_registry.get(model).effective_max_output_tokens == output
            assert len(reads) == 1
        loop._apply_config_menu_changes_to_session(session=session, cfg=config("gemini-4-carbon"))
        assert session.client.route_identity.protocol == "openai_compat"
        assert session.conversation_compactor._main_client is session.client
        assert len(reads) == 1
        monkeypatch.setattr(
            "alysis_code.config.resolve_api_key",
            lambda cfg: SimpleNamespace(key="other-fixture", source="fixture"),
        )
        paid.clear()
        loop._apply_config_menu_changes_to_session(session=session, cfg=config("gemini-4-neon"))
        assert len(reads) == 2
        assert session.client.route_identity.protocol == "openai_compat"
        assert session.client.declared_output_limit_for_model() == 65_536
    finally:
        session.close()


@pytest.mark.parametrize("state", ["granted", "offline", "legacy"])
def test_standalone_resume_selects_the_transport_before_history_replay(tmp_path, account, state):
    reads, paid = account
    if state == "offline":
        paid.clear()
    if state == "legacy":
        paid["models"] = [{"model": "gemini-4-neon"}]
    session = _chat(tmp_path, "gemini-4-neon", "resume")
    try:
        protocol = "gemini_generate_content" if state == "granted" else "openai_compat"
        assert session.client.route_identity.protocol == protocol
        assert session.client.reasoning_effort == "high"
        assert len(reads) == 1
    finally:
        session.close()


def test_standalone_run_applies_the_verified_limit_before_the_first_turn(
    monkeypatch, tmp_path, account
):
    cfg = config("gemini-4-hydrogen")
    cfg.skills_enabled = False
    monkeypatch.setattr(cli, "load_config", lambda: cfg)
    monkeypatch.setattr(cli, "_resolve_api_key_override", lambda **kwargs: "fixture")
    observed = []

    def capture(session, instruction, **kwargs):
        observed.append((session.client.route_identity.protocol, session.client._plan_output_limit))
        return 0

    monkeypatch.setattr(AgentSession, "run_turn", capture)
    result = CliRunner().invoke(
        cli.app,
        ["run", "検証", "--path", str(tmp_path), "--mode", "readonly", "--no-log"],
    )
    assert result.exit_code == 0, (result.exception, result.output)
    assert observed == [("gemini_generate_content", (cfg.model, 120_000))]
    assert len(account[0]) == 1


@pytest.mark.parametrize("with_output_directory", [False, True], ids=["code", "work"])
def test_desktop_creation_uses_only_the_bridge_snapshot(
    tmp_path, account, monkeypatch, with_output_directory
):
    from alysis_code.ide import stdio_bridge
    from tests.test_ide_stdio_bridge import _send_bridge_request

    cfg = config("gemini-4-neon")
    cfg.skills_enabled = False
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: cfg)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='fixture'\n")
    params = {"workspace": str(tmp_path), "mode": "readonly", "no_log": True}
    if with_output_directory:
        params["task_output_directory"] = str(tmp_path / "Results")
    out = io.StringIO()
    bridge = stdio_bridge.StdioBridge(stdout=out)
    try:
        reply = _send_bridge_request(bridge, out, "session.create", params)
        sid = reply["result"]["session_id"]
        engine = bridge._sessions[sid].agent_session
        assert not hasattr(engine, "_cli_plan_limits")
        assert bool(getattr(engine, "host_task_output_directory", None)) == with_output_directory
        for client in (engine.client, engine.conversation_compactor.compactor_client):
            assert client.route_identity.protocol == "gemini_generate_content"
        for _ in range(2):
            ctx = _send_bridge_request(bridge, out, "session.context", {"session_id": sid})[
                "result"
            ]
            assert ctx["effective_max_output_tokens"] == ctx["context_window_tokens"] == 1_000_000
            assert ctx["effective_input_budget"] == 949_488
        assert len(account[0]) == 1
    finally:
        bridge.close()
