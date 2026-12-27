from __future__ import annotations

import io
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from alysis_code.config import AppConfig
from alysis_code.ide import stdio_bridge
from alysis_code.ide.prompt_queue import DurablePromptQueue
from alysis_code.ide.stdio_bridge import ApprovalScopeRecord, BridgeJob, StdioBridge
from alysis_code.permission_policy import PermissionPolicyError, PermissionPolicyStore
from alysis_code.surface.types import ApprovalDecision, ApprovalRequest


def _request(method: str, params: dict[str, Any], request_id: str) -> str:
    return (
        json.dumps(
            {
                "protocol_version": "1",
                "id": request_id,
                "method": method,
                "params": params,
            }
        )
        + "\n"
    )


def _response(output: io.StringIO, request_id: str) -> dict[str, Any]:
    return next(
        json.loads(line)
        for line in output.getvalue().splitlines()
        if json.loads(line).get("id") == request_id
    )


def test_permission_rule_protocol_is_explainable_and_redacts_commands(tmp_path: Path) -> None:
    output = io.StringIO()
    bridge = StdioBridge(
        stdout=output,
        permission_policy_store=PermissionPolicyStore(tmp_path / "permission.json"),
        prompt_queue=DurablePromptQueue(tmp_path / "queue.sqlite3"),
    )

    bridge.process_line(
        _request(
            "permission.rules.grant",
            {
                "effect": "allow",
                "tool_pattern": "shell_run",
                "command_pattern": "pytest tests/*",
                "confirm": True,
            },
            "grant",
        )
    )
    granted = _response(output, "grant")["result"]["rule"]
    assert granted["has_command_pattern"] is True
    assert "command_pattern" not in granted

    bridge.process_line(_request("permission.rules.list", {}, "list"))
    listed = _response(output, "list")["result"]
    assert listed["command_patterns_redacted"] is True
    assert "pytest" not in json.dumps(listed)

    bridge.process_line(
        _request(
            "permission.evaluate",
            {"tool_name": "shell_run", "command": "pytest tests/unit"},
            "evaluate",
        )
    )
    evaluation = _response(output, "evaluate")["result"]
    assert evaluation["decision"] == "allow"
    assert evaluation["matched_rule_id"] == granted["id"]
    assert evaluation["reason"] == "matched_rule"

    bridge.process_line(
        _request(
            "permission.rules.revoke",
            {"rule_id": granted["id"], "yes": True},
            "revoke",
        )
    )
    assert _response(output, "revoke")["result"]["status"] == "revoked"
    bridge.close()


def test_permission_sensitive_override_and_session_grant_revocation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text("[project]\nname='demo'\n", encoding="utf-8")
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(tmp_path / "data"))
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: AppConfig(model="test-model"))

    class FakeSession:
        store = SimpleNamespace(session_artifact_root=tmp_path / "artifacts")

        def close(self) -> None:
            return

    output = io.StringIO()
    store = PermissionPolicyStore(tmp_path / "permission.json")
    store.grant("allow", tool_pattern="fs_write")
    bridge = StdioBridge(
        stdout=output,
        create_session_fn=lambda **_kwargs: FakeSession(),
        permission_policy_store=store,
        prompt_queue=DurablePromptQueue(tmp_path / "queue.sqlite3"),
    )
    bridge.process_line(
        _request(
            "session.create",
            {
                "workspace": os.fspath(workspace),
                "mode": "review",
                "model": "test-model",
                "session_id": "permission-session",
            },
            "create",
        )
    )

    bridge.process_line(
        _request(
            "permission.evaluate",
            {
                "tool_name": "fs_write",
                "workspace": os.fspath(workspace),
                "paths": [".env"],
            },
            "sensitive",
        )
    )
    assert _response(output, "sensitive")["result"] == {
        "decision": "ask",
        "reason": "sensitive_resource_requires_approval",
        "matched_rule_id": "override:sensitive",
        "matched_rule_source": "builtin_safety",
        "specificity": 2_147_483_647,
    }

    assert "error" not in _response(output, "create"), _response(output, "create")
    session = bridge._sessions["permission-session"]
    session.approved_approval_scopes.append(
        ApprovalScopeRecord(
            kind="fs_write",
            scope={"type": "exact_file_set", "kind": "fs_write", "files": ["safe.txt"]},
            key="test-key",
        )
    )
    bridge.process_line(
        _request("permission.session.list", {"session_id": session.session_id}, "grants")
    )
    grants = _response(output, "grants")["result"]["grants"]
    assert len(grants) == 1
    assert "files" not in json.dumps(grants)

    bridge.process_line(
        _request(
            "permission.session.revoke",
            {"session_id": session.session_id, "grant_id": grants[0]["id"]},
            "session-revoke",
        )
    )
    assert _response(output, "session-revoke")["result"]["status"] == "revoked"
    assert session.approved_approval_scopes == []
    bridge.close()


def test_permission_evaluate_detects_workspace_symlink_escape(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    external = tmp_path / "external"
    workspace.mkdir()
    external.mkdir()
    link = workspace / "linked"
    try:
        link.symlink_to(external, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks are unavailable on this host")

    output = io.StringIO()
    store = PermissionPolicyStore(tmp_path / "permission.json")
    store.grant("allow", tool_pattern="fs_write", path_pattern="linked/**")
    bridge = StdioBridge(
        stdout=output,
        permission_policy_store=store,
        prompt_queue=DurablePromptQueue(tmp_path / "queue.sqlite3"),
    )

    bridge.process_line(
        _request(
            "permission.evaluate",
            {
                "tool_name": "fs_write",
                "workspace": os.fspath(workspace),
                "paths": ["linked/output.txt"],
            },
            "symlink-escape",
        )
    )

    result = _response(output, "symlink-escape")["result"]
    assert result["decision"] == "ask"
    assert result["reason"] == "external_directory_requires_approval"
    assert result["matched_rule_id"] == "override:external_directory"
    bridge.close()


@pytest.fixture
def approval_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pyproject.toml").write_text("[project]\nname='approval-fixture'\n")
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(tmp_path / "data"))
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: AppConfig(model="test-model"))
    fake = SimpleNamespace(
        store=SimpleNamespace(session_artifact_root=tmp_path / "artifacts"), close=lambda: None
    )
    store = PermissionPolicyStore(tmp_path / "permission.json")
    bridge = StdioBridge(
        stdout=io.StringIO(),
        create_session_fn=lambda **_kwargs: fake,
        permission_policy_store=store,
        prompt_queue=DurablePromptQueue(tmp_path / "queue.sqlite3"),
    )
    bridge.process_line(
        _request(
            "session.create",
            {
                "workspace": os.fspath(workspace),
                "mode": "review",
                "session_id": "approval-session",
            },
            "create",
        )
    )
    try:
        yield bridge, bridge._sessions["approval-session"], store
    finally:
        bridge.close()


@pytest.mark.parametrize(
    "path,metadata,ask_rule",
    [
        (".env", {}, False),
        ("../external.txt", {}, False),
        ("safe.txt", {"mandatory_explicit_approval": True}, False),
        ("safe.txt", {"allow_for_session_disabled": True}, False),
        ("safe.txt", {}, True),
    ],
)
def test_one_time_safety_and_explicit_ask_override_cached_grants(
    approval_bridge,
    path: str,
    metadata: dict,
    ask_rule: bool,
) -> None:
    bridge, session, store = approval_bridge
    request = ApprovalRequest(
        kind="fs_write", reason="write", preview="write fixture", files=[path], metadata=metadata
    )
    scope, key, _ = stdio_bridge._approval_scope_for_request("fs_write", request)
    session.approved_approval_scopes.append(
        ApprovalScopeRecord(kind="fs_write", scope=scope, key=key)
    )
    if ask_rule:
        store.grant("ask", tool_pattern="fs_write", path_pattern=path)
    prompts = []

    def respond(event):
        if getattr(event, "payload", {}).get("kind") != "approval":
            return
        prompts.append(event.payload)
        previous_policy = stdio_bridge.approval_policy_fingerprint(
            mode=session.mode,
            kind="fs_write",
            destructive=False,
            allow_for_session_supported=True,
        )
        assert event.payload["policy_fingerprint"] != previous_policy
        with pytest.raises(stdio_bridge.ProtocolError) as mismatch:
            bridge._resolve_approval(
                session=session,
                approval_id=event.payload["approval_id"],
                allow=True,
                allow_for_session=True,
                response_bindings={**event.payload, "policy_fingerprint": previous_policy},
                request_id="previous-policy",
            )
        assert mismatch.value.code == "approval_binding_mismatch"
        bridge._resolve_approval(
            session=session,
            approval_id=event.payload["approval_id"],
            allow=False,
            allow_for_session=False,
            response_bindings=event.payload,
            request_id="decision",
        )

    decision = bridge._request_approval(session, request, respond)
    assert decision.allow is False
    assert len(prompts) == 1
    assert prompts[0]["allow_for_session_supported"] is False


@pytest.mark.parametrize("kind,path", [("fs_read", ".env"), ("fs_delete", "safe.txt")])
def test_sensitive_approval_cannot_create_a_session_grant(approval_bridge, kind, path) -> None:
    bridge, session, _ = approval_bridge
    prompts = []

    def respond(event):
        if getattr(event, "payload", {}).get("kind") == "approval":
            prompts.append(event.payload)
            bridge._resolve_approval(
                session=session,
                approval_id=event.payload["approval_id"],
                allow=True,
                allow_for_session=True,
                response_bindings=event.payload,
                request_id="decision",
            )

    request = ApprovalRequest(
        kind=kind, reason="approval", preview="sensitive or destructive fixture", files=[path]
    )
    for _ in range(2):
        decision = bridge._request_approval(session, request, respond)
        assert decision.allow and not decision.allow_for_session
    assert len(prompts) == 2
    assert all(prompt["allow_for_session_supported"] is False for prompt in prompts)
    assert session.approved_approval_scopes == []


def test_revoked_grant_is_not_resurrected_by_approval_waiter(approval_bridge) -> None:
    bridge, session, _ = approval_bridge

    def respond(event):
        if getattr(event, "payload", {}).get("kind") == "approval":
            bridge._resolve_approval(
                session=session,
                approval_id=event.payload["approval_id"],
                allow=True,
                allow_for_session=True,
                response_bindings=event.payload,
                request_id="decision",
            )
            grants = bridge._permission_session_list(
                stdio_bridge.ProtocolRequest(
                    protocol_version="1",
                    id="list",
                    method="permission.session.list",
                    params={"session_id": session.session_id},
                )
            )["grants"]
            bridge.process_line(
                _request(
                    "permission.session.revoke",
                    {"session_id": session.session_id, "grant_id": grants[0]["id"]},
                    "revoke",
                )
            )

    decision = bridge._request_approval(
        session,
        ApprovalRequest(kind="fs_write", reason="write", preview="fixture", files=["safe.txt"]),
        respond,
    )
    assert decision.allow
    assert session.approved_approval_scopes == []


def test_policy_failure_denies_even_a_cached_session_grant(
    approval_bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge, session, store = approval_bridge
    request = ApprovalRequest(
        kind="fs_write", reason="write", preview="fixture", files=["safe.txt"]
    )
    scope, key, _ = stdio_bridge._approval_scope_for_request("fs_write", request)
    session.approved_approval_scopes.append(
        ApprovalScopeRecord(kind="fs_write", scope=scope, key=key)
    )

    def fail(_request, **_kwargs):
        raise PermissionPolicyError("invalid policy request")

    monkeypatch.setattr(store, "evaluate", fail)
    events = []
    decision = bridge._request_approval(session, request, events.append)
    assert not decision.allow
    assert not any(getattr(event, "payload", {}).get("kind") == "approval" for event in events)


def test_standing_approval_applies_the_rules_the_card_would(
    approval_bridge, monkeypatch: pytest.MonkeyPatch
) -> None:
    # "Approve for me" consults these before its reviewer; a person's rules always win.
    bridge, session, store = approval_bridge
    command = ApprovalRequest(
        kind="shell_run", reason="r", preview="make build", command="make build"
    )
    assert bridge._standing_approval(session, command) is None

    write = ApprovalRequest(kind="fs_write", reason="w", preview="p", files=["safe.txt"])
    scope, key, _ = stdio_bridge._approval_scope_for_request("fs_write", write)
    session.approved_approval_scopes.append(
        ApprovalScopeRecord(kind="fs_write", scope=scope, key=key)
    )
    assert bridge._standing_approval(session, write).outcome == "allow"

    for path in (".env", "../external.txt"):
        sensitive = ApprovalRequest(kind="fs_write", reason="w", preview="p", files=[path])
        assert bridge._standing_approval(session, sensitive).outcome == "ask_person"

    rule = store.grant("deny", tool_pattern="shell_run", command_pattern="make build")
    assert bridge._standing_approval(session, command).outcome == "deny"
    store.revoke(rule.id)
    rule = store.grant("ask", tool_pattern="shell_run", command_pattern="make build")
    assert bridge._standing_approval(session, command).outcome == "ask_person"
    store.revoke(rule.id)
    store.grant("allow", tool_pattern="shell_run", command_pattern="make build")
    assert bridge._standing_approval(session, command).outcome == "allow"

    def fail(_request, **_kwargs):
        raise PermissionPolicyError("invalid policy request")

    monkeypatch.setattr(store, "evaluate", fail)
    assert bridge._standing_approval(session, command).outcome == "deny"


@pytest.mark.parametrize("name", ["notes.txt", "Σημειώσεις.txt"])
def test_a_rule_or_answer_for_a_project_file_does_not_allow_an_outside_one(
    approval_bridge, tmp_path_factory, name
) -> None:
    from dataclasses import replace

    bridge, session, store = approval_bridge
    folder = tmp_path_factory.mktemp("outside")
    inside = ApprovalRequest(kind="fs_write", reason="w", preview="p", files=[name])
    outside = replace(inside, files=[str(folder / name)], outside_folder=str(folder))
    scope, key, _ = stdio_bridge._approval_scope_for_request("fs_write", inside)
    session.approved_approval_scopes.append(
        ApprovalScopeRecord(kind="fs_write", scope=scope, key=key)
    )
    assert bridge._standing_approval(session, inside).outcome == "allow"
    assert bridge._standing_approval(session, outside) is None
    session.approved_approval_scopes.clear()
    # A rule can't name a path outside the project: one that restricts still counts there.
    for effect, expected in (("deny", "deny"), ("ask", "ask_person")):
        rule = store.grant(effect, tool_pattern="fs_write", path_pattern=name)
        assert bridge._standing_approval(session, inside).outcome == expected
        assert bridge._standing_approval(session, outside).outcome == expected
        store.revoke(rule.id)
    store.grant("allow", tool_pattern="fs_write", path_pattern=name)
    assert bridge._standing_approval(session, inside).outcome == "allow"
    assert bridge._standing_approval(session, outside) is None

    cards = []

    def answer(event):
        payload = getattr(event, "payload", {})
        if payload.get("kind") != "approval" or "preview" not in payload:
            return
        cards.append(payload)
        pending = session.pending_approvals[payload["approval_id"]]
        pending.decision = ApprovalDecision(allow=False)
        pending.done.set()

    assert bridge._request_approval(session, inside, answer).allow and not cards
    assert not bridge._request_approval(session, outside, answer).allow
    assert cards[0]["files"] == [str(folder / name)] == cards[0]["action"]["files"]
    # An answer for the chat covers that same file from then on.
    assert cards[0]["allow_for_session_supported"]
    session.approved_approval_scopes.append(
        ApprovalScopeRecord(kind="fs_write", scope=cards[0]["scope"], key="outside")
    )
    assert bridge._request_approval(session, outside, answer).allow and len(cards) == 1


def test_validated_authentication_requires_person_and_never_bypasses_deny(approval_bridge):
    from alysis_code.agent.scoped_access import SandboxAccessApproval

    bridge, session, store = approval_bridge
    request = SandboxAccessApproval(
        kind="sandbox_access",
        reason="Use existing authentication",
        preview="{}",
        files=[str(session.root / ".env")],
        command="service status",
        authentication=True,
        metadata={"allow_for_session_disabled": True},
    )
    assert bridge._standing_approval(session, request).outcome == "ask_person"
    for effect, expected in (("allow", "ask_person"), ("ask", "ask_person"), ("deny", "deny")):
        rule = store.grant(effect, tool_pattern="sandbox_access")
        assert bridge._standing_approval(session, request).outcome == expected
        store.revoke(rule.id)


def test_external_metadata_reaches_reviewer_without_weakening_file_or_policy_checks(
    approval_bridge,
):
    from dataclasses import replace

    from alysis_code.agent.artifact_output_observation import FileMetadataApproval

    bridge, session, store = approval_bridge
    path = str(session.root.parent / "outside" / "result.txt")
    request = FileMetadataApproval(
        kind="fs_read",
        reason="Verify output metadata",
        preview="lstat",
        files=[path],
        metadata={"access": "read", "external_directory": True},
    )
    assert bridge._standing_approval(session, request) is None
    # The same untrusted metadata on an ordinary read cannot opt into this route.
    ordinary = ApprovalRequest(
        kind=request.kind,
        reason=request.reason,
        preview=request.preview,
        files=request.files,
        metadata=request.metadata,
    )
    assert bridge._standing_approval(session, ordinary).outcome == "ask_person"
    sensitive = replace(request, files=[str(session.root.parent / ".env")])
    assert bridge._standing_approval(session, sensitive).outcome == "ask_person"
    mandatory = replace(request, metadata={"mandatory_explicit_approval": True})
    assert bridge._standing_approval(session, mandatory).outcome == "ask_person"
    for effect, expected in (("ask", "ask_person"), ("deny", "deny"), ("allow", "allow")):
        rule = store.grant(effect, tool_pattern="fs_read")
        assert bridge._standing_approval(session, request).outcome == expected
        assert bridge._standing_approval(session, sensitive).outcome == (
            "deny" if effect == "deny" else "ask_person"
        )
        store.revoke(rule.id)


def test_helper_thread_approval_goes_out_under_the_job_its_binding_names(approval_bridge) -> None:
    """QA-006: a subagent thread has no job on the event surface. Its approval named the active job
    in the binding but went out with a null job in the envelope, and the host stopped the engine."""
    bridge, session, _ = approval_bridge
    session.active_job = BridgeJob(
        job_id="job-parent", session_id=session.session_id, created_at=""
    )
    request = ApprovalRequest(kind="fs_write", reason="write", preview="write", files=["safe.txt"])
    seen: list[tuple[str | None, str | None, str | None]] = []
    outcome: dict[str, Any] = {}

    def respond(event):
        payload = getattr(event, "payload", {})
        seen.append((payload.get("kind"), session.surface.context.job_id, payload.get("job_id")))
        if payload.get("kind") != "approval":
            return
        bridge._resolve_approval(
            session=session,
            approval_id=payload["approval_id"],
            allow=False,
            allow_for_session=False,
            response_bindings=payload,
            request_id="decision",
        )

    def helper() -> None:
        outcome["decision"] = bridge._request_approval(session, request, respond)
        outcome["job_after"] = session.surface.context.job_id

    worker = threading.Thread(target=helper, name="subagent-batch_0")
    worker.start()
    worker.join(timeout=10)
    session.active_job = None
    assert outcome["decision"].allow is False
    prompts = [entry for entry in seen if entry[0] == "approval"]
    assert prompts and prompts[0][2] == "job-parent"
    assert [envelope_job for _, envelope_job, _ in seen] == ["job-parent"] * len(seen)
    assert outcome["job_after"] is None


def test_turn_thread_approval_keeps_its_own_job(approval_bridge) -> None:
    bridge, session, _ = approval_bridge
    session.active_job = BridgeJob(
        job_id="job-parent", session_id=session.session_id, created_at=""
    )
    session.surface.with_job("job-turn")
    request = ApprovalRequest(kind="fs_write", reason="write", preview="write", files=["safe.txt"])
    seen: list[tuple[str | None, str | None]] = []

    def respond(event):
        payload = getattr(event, "payload", {})
        seen.append((session.surface.context.job_id, payload.get("job_id")))
        if payload.get("kind") == "approval":
            bridge._resolve_approval(
                session=session,
                approval_id=payload["approval_id"],
                allow=False,
                allow_for_session=False,
                response_bindings=payload,
                request_id="decision",
            )

    try:
        assert bridge._request_approval(session, request, respond).allow is False
        assert seen[0] == ("job-turn", "job-turn")
        assert session.surface.context.job_id == "job-turn"
    finally:
        session.surface.with_job(None)
        session.active_job = None


@pytest.mark.parametrize("kind", ["sandbox_access", "shell_run"])
def test_lr49_person_cards_ignore_old_scope_and_allow_rules(approval_bridge, kind):
    from dataclasses import replace

    from alysis_code.agent.scoped_access import SandboxAccessApproval
    from alysis_code.approval_scope import exact_command_scope

    bridge, session, store = approval_bridge
    command = "git push git@github.com:owner/b.git HEAD:feature"
    ordinary = ApprovalRequest(
        kind,
        "fixture",
        command,
        command=command,
        allow_for_session_scope=exact_command_scope(command, kind=kind),
    )
    scope, key, _ = stdio_bridge._approval_scope_for_request(kind, ordinary)
    session.approved_approval_scopes.append(ApprovalScopeRecord(kind=kind, scope=scope, key=key))
    store.grant("allow", tool_pattern=kind)
    metadata = {
        "mandatory_explicit_approval": True,
        "always_ask_person": True,
        "allow_for_session_disabled": True,
    }
    request = (
        SandboxAccessApproval(
            kind, "fixture", command, command=command, authentication=True, metadata=metadata
        )
        if kind == "sandbox_access"
        else replace(ordinary, metadata=metadata, allow_for_session_scope=None)
    )
    prompts = []

    def respond(event):
        if getattr(event, "payload", {}).get("kind") != "approval":
            return
        prompts.append(event.payload)
        bridge._resolve_approval(
            session=session,
            approval_id=event.payload["approval_id"],
            allow=True,
            allow_for_session=True,
            response_bindings=event.payload,
            request_id="decision",
        )

    for _ in range(2):
        assert bridge._standing_approval(session, request).outcome == "ask_person"
        decision = bridge._request_approval(session, request, respond)
        assert decision.allow and not decision.allow_for_session
    assert len(prompts) == 2
    assert all(not p["allow_for_session_supported"] for p in prompts)


def test_an_answer_for_this_chat_holds_in_the_folder_it_was_given_for(
    approval_bridge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A command allowed in one folder ran in the next one without a question."""
    from rich.console import Console

    from alysis_code.agent_loop import build_tools
    from alysis_code.sandbox_runner import HostShellRunner
    from alysis_code.session_store import SessionStore
    from alysis_code.surface.noop_surface import NoopSurface

    # As in a sandbox: what the command does elsewhere is no question here.
    monkeypatch.setattr(
        "alysis_code.command_review_rules.github_write_reason", lambda *_a, **_k: None
    )
    bridge, session, _ = approval_bridge
    asked: list[str] = []

    class Surface(NoopSurface):
        host_managed_approvals = True

        def standing_approval(self, request):
            return bridge._standing_approval(session, request)

        def request_approval(self, request):
            def respond(event):
                payload = getattr(event, "payload", {})
                if payload.get("kind") == "approval":
                    asked.append(Path(request.metadata["cwd"]).name)
                    bridge._resolve_approval(
                        session=session,
                        approval_id=payload["approval_id"],
                        allow=True,
                        allow_for_session=True,
                        response_bindings=payload,
                        request_id="decision",
                    )

            return bridge._request_approval(session, request, respond)

    def shell(root: Path):
        for folder in ("web", "server"):
            (root / folder).mkdir(parents=True)
        return build_tools(
            root=root,
            console=Console(file=io.StringIO()),
            surface=Surface(),
            store=SessionStore(
                enabled=False,
                sessions_dir=tmp_path / "sessions",
                session_id="for-this-chat",
                cwd=os.fspath(root),
                repo_root=os.fspath(root),
            ),
            mode="review",
            yes=False,
            non_interactive=False,
            shell_runner=HostShellRunner(),
        )["shell_run"]

    project = shell(session.root)
    for folder in ("web", "web", "server", "server", "web"):
        project.run({"cmd": "mkdir made", "cwd": folder})
    assert asked == ["web", "server"]
    # A helper's own copy of the project is no other folder, as for files.
    shell(tmp_path / "copy").run({"cmd": "mkdir made", "cwd": "web"})
    assert asked == ["web", "server"]
