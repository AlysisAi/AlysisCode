"""A session names itself after the product it was opened in, and says when no one can answer
an approval, so the rules the host adds never contradict who the agent is or how it acts."""

from pathlib import Path
from types import SimpleNamespace

import pytest

from alysis_code.agent.prompt_context import (
    PRODUCT_OPENINGS,
    SYSTEM_PROMPT,
    _environment_context_message,
    approvals_can_be_answered,
    system_prompt_for,
)
from alysis_code.agent.session import create_session
from alysis_code.config import AppConfig


def test_each_product_names_itself_over_one_shared_body() -> None:
    work, code = system_prompt_for("work"), system_prompt_for("code")
    assert work.startswith("You are Alysis Work,")
    assert code.startswith("You are Alysis Code,")
    assert SYSTEM_PROMPT == code == system_prompt_for(None)
    assert work.removeprefix(PRODUCT_OPENINGS["work"]) == code.removeprefix(
        PRODUCT_OPENINGS["code"]
    )
    assert "You are Alysis Code" not in work and "Alysis Code's product identity" not in work
    with pytest.raises(ValueError):
        system_prompt_for("desktop")


def test_session_create_passes_the_hosts_product(tmp_path, monkeypatch) -> None:
    import alysis_code.ide.stdio_bridge as module
    from alysis_code.ide.health import capabilities_payload
    from alysis_code.ide.protocol import ProtocolError, ProtocolRequest

    monkeypatch.setattr(module, "load_config", lambda: AppConfig(model="test-model"))
    seen: list[dict] = []

    def fake_create_session(**kwargs):
        seen.append(kwargs)
        return SimpleNamespace(close=lambda: None)

    bridge = module.StdioBridge(create_session_fn=fake_create_session)

    def request(session_id, extra):
        params = {"session_id": session_id, "workspace": str(tmp_path), "mode": "review", **extra}
        return ProtocolRequest(
            id=session_id, method="session.create", params=params, protocol_version="1"
        )

    bridge._session_create(request("work-chat", {"product": "work"}))
    bridge._session_create(request("code-chat", {"product": "code"}))
    bridge._session_create(request("older-host", {}))
    assert [kwargs.get("product") for kwargs in seen] == ["work", "code", None]
    assert "product" not in seen[2]
    for bad in ("desktop", "Work", "", 3, None):
        with pytest.raises(ProtocolError):
            bridge._session_create(request(f"bad-{len(seen)}-{bad!r}", {"product": bad}))
    assert capabilities_payload()["features"]["session_product"] == {"version": 1}


@pytest.mark.parametrize(
    ("product", "opening"), [("work", "You are Alysis Work,"), (None, "You are Alysis Code,")]
)
def test_a_session_opened_in_a_product_says_it_is_that_product(
    tmp_path: Path, monkeypatch, product, opening
) -> None:
    monkeypatch.delenv("ALYSIS_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    session = create_session(
        cfg=AppConfig(model="test-model"),
        root=tmp_path,
        mode="readonly",
        yes=False,
        max_steps=1,
        no_log=True,
        api_key_override="override-key",
        **({"product": product} if product else {}),
    )
    try:
        assert str(session.messages[0]["content"] or "").startswith(opening)
    finally:
        session.close()


def test_only_an_unattended_run_is_told_approvals_are_unavailable() -> None:
    host_app = SimpleNamespace(host_managed_approvals=True)
    helper_of_host_app = SimpleNamespace(_parent_surface=host_app)
    nobody = SimpleNamespace()
    assert approvals_can_be_answered(non_interactive=False, surface=nobody)
    assert approvals_can_be_answered(non_interactive=True, surface=host_app)
    assert approvals_can_be_answered(non_interactive=True, surface=helper_of_host_app)
    assert not approvals_can_be_answered(non_interactive=True, surface=nobody)
    assert not approvals_can_be_answered(non_interactive=True, surface=None)

    def environment(available: bool) -> str:
        return _environment_context_message(
            mode="review",
            yes=False,
            non_interactive=True,
            deny_write_prefixes=[],
            allow_write_globs=None,
            verification_enabled=True,
            recommended_verification_commands=None,
            authoritative_verification_commands=None,
            verification_selection_source=None,
            verification_selection_reason=None,
            verification_contract_type=None,
            verification_authoritative=False,
            one_shot_execution=False,
            approvals_available=available,
        )

    assert "approvals: unavailable" in environment(False).splitlines()
    assert "approvals: unavailable" not in environment(True)
    assert "`approvals: unavailable`" in SYSTEM_PROMPT
    assert "Non-interactive runs avoid approval-gated actions" not in SYSTEM_PROMPT


def test_a_desktop_session_is_not_told_to_avoid_actions_that_wait_for_its_user(
    tmp_path: Path, monkeypatch
) -> None:
    from alysis_code.surface.noop_surface import NoopSurface

    class HostAppSurface(NoopSurface):
        # As ProtocolEventSurface: the desktop app shows approvals to its user.
        host_managed_approvals = True

    monkeypatch.delenv("ALYSIS_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    sessions = {}
    for name, surface in (("desktop", HostAppSurface()), ("unattended", None)):
        sessions[name] = create_session(
            cfg=AppConfig(model="test-model"),
            root=tmp_path,
            mode="review",
            yes=False,
            max_steps=1,
            no_log=True,
            api_key_override="override-key",
            non_interactive=True,
            **({"surface": surface} if surface is not None else {}),
        )
    try:
        lines = {
            name: "\n".join(
                str(message.get("content") or "") for message in session.messages
            ).splitlines()
            for name, session in sessions.items()
        }
        assert "approvals: unavailable" not in lines["desktop"]
        assert "approvals: unavailable" in lines["unattended"]
    finally:
        for session in sessions.values():
            session.close()


def test_reports_name_files_the_way_the_host_app_says() -> None:
    # Work shows files as cards and names them by file name; the Engine must not insist on paths.
    from alysis_code.agent import prompt_guidance

    for profile in prompt_guidance._WORKFLOW:
        text = prompt_guidance.render_guidance("workflow", profile)
        if "repo-root-relative path" in text and "created" in text:
            assert "unless the host app's instructions say how to refer to files" in text
    assert "Name every file you created or modified by repo-root-relative path" not in SYSTEM_PROMPT
