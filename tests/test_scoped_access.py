"""Operation grants must cross the approval authority, never mutate session policy."""

import io
import json
import os
import socket
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
from rich.console import Console
from test_approval_review import _reviewer, _Surface

from alysis_code.agent.action_approval import action_needs_person, decide_action_approval
from alysis_code.agent.errors import (
    AgentRuntimeError,
    ApprovalDeclinedError,
    ApprovalReviewDeniedError,
)
from alysis_code.agent.sandbox_access_store import SandboxAccessStore
from alysis_code.agent.scoped_access import SandboxAccessApproval, ScopedAccess, directory_identity
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.config import ConfigError
from alysis_code.host_file_policy import HostFilePolicy, HostFilePolicyError
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision, ApprovalRequest, StandingApproval
from alysis_code.terminal_manager import TerminalManager


@pytest.fixture
def access(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "private-config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "private-data"))
    root = tmp_path / "project"
    root.mkdir()
    extra = tmp_path / "assets"
    extra.mkdir()
    requests, events = [], []
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="windows-mxc"),
    )
    manager = ScopedAccess(
        root=root,
        settings=ShellSandboxSettings(backend="windows-mxc"),
        enabled=True,
        policy=HostFilePolicy((), ()),
        approve=lambda req: requests.append(req) or ApprovalDecision(True),
        record=lambda *event: events.append(event),
    )
    return manager, extra, requests, events


@pytest.mark.parametrize("tool", ["fs_read", "fs_write", "fs_list"])
def test_selected_project_folders_are_local_until_detached(access, tool):
    from alysis_code.project_folders import folder_scope

    manager, extra, requests, _ = access
    args = {"root_path": str(extra)} if tool == "fs_list" else {"path": str(extra / "data.txt")}
    with folder_scope(manager.root, [str(extra)]):
        assert manager.external_file_root(tool, args) is None
        assert not requests
    # Detaching restores the ordinary external-access approval for this call.
    identity = manager.external_file_root(tool, args)
    assert identity is not None and identity.path == str(extra)
    assert len(requests) == 1


def test_files_for_one_pdf_are_asked_for_like_any_other_file(access):
    manager, extra, requests, _ = access
    sources = [{"path": "inside.pdf"}, {"path": str(extra / "Αναφορά.docx"), "pages": "2"}]
    args = {"action": "create", "sources": sources, "output": "all.pdf"}
    with pytest.raises(ConfigError, match="only from one folder"):
        manager.external_file_root("document_operation", args)
    del sources[0]
    identity = manager.external_file_root("document_operation", args)
    assert identity is not None and identity.path == str(extra)
    assert len(requests) == 1


def test_copy_between_selected_project_folders_needs_no_external_grant(access):
    from alysis_code.project_folders import folder_scope

    manager, extra, requests, _ = access
    args = {
        "source_path": str(manager.root / "data.txt"),
        "destination_path": str(extra / "copy.txt"),
    }
    with folder_scope(manager.root, [str(extra)]):
        assert manager.external_file_root("fs_copy", args) is None
    assert not requests


def test_grant_is_exact_reviewed_temporary_and_strict(access):
    manager, extra, requests, events = access
    baseline = manager.settings
    grant = manager.prepare(
        {"network": True, "local_preview": True, "read_folders": [str(extra)]},
        command="node preview.js",
        tool="shell_run",
    )
    assert manager.settings is baseline
    assert baseline.network == "off" and baseline.preview_access == "auto"
    assert grant.settings.network == "on" and grant.settings.preview_access == "local"
    assert grant.settings.windows_read_roots == (str(extra),)
    assert not grant.settings.additional_workspace_roots
    assert grant.settings.mode == "strict" and grant.settings.unavailable_fallback == "refuse"
    assert isinstance(requests[0], SandboxAccessApproval)
    assert json.loads(requests[0].preview)["lan_ingress"] is False
    assert events[0][0] == "sandbox_access_granted"
    assert manager.prepare(None, command="next", tool="shell_run").settings is baseline


def test_a_folder_let_written_for_one_command_is_not_made_a_project(access, tmp_path):
    """Names are reserved in projects. In the person's "Reports" folder they broke copies and zips."""
    manager, extra, _, _ = access
    grant = manager.prepare({"write_folders": [str(extra)]}, command="copy", tool="shell_run")
    assert grant.settings.additional_workspace_roots == (str(extra),)
    assert grant.settings.windows_plain_write_roots == (str(extra),)
    assert not manager.settings.windows_plain_write_roots
    # A folder that is attached to the session is a project and stays one.
    attached = ScopedAccess(
        root=manager.root,
        settings=replace(manager.settings, additional_workspace_roots=(str(extra),)),
        enabled=True,
        policy=HostFilePolicy((), ()),
        approve=lambda req: ApprovalDecision(True),
        record=lambda *event: None,
    )
    other = tmp_path / "other"
    other.mkdir()
    grant = attached.prepare(
        {"write_folders": [str(extra), str(other)]}, command="copy", tool="shell_run"
    )
    assert grant.settings.windows_plain_write_roots == (str(other),)


@pytest.mark.parametrize(
    "proposal", [{}, {"reason": "Inspect HEAD"}, {"scope": "operation", "reason": "Inspect HEAD"}]
)
def test_descriptive_permissions_do_not_create_an_approval(access, proposal):
    manager, _, requests, events = access
    grant = manager.prepare(proposal, command="git status", tool="shell_run")
    assert grant.settings is manager.settings
    assert not requests and not events


def test_descriptive_permissions_still_validate_retained_access(access):
    manager, extra, requests, _ = access
    manager.events_since = lambda _: ([], 0)
    manager.prepare(
        {"read_folders": [str(extra)], "scope": "turn"}, command="first", tool="shell_run"
    )
    reused = []
    manager.validate_reuse = lambda request: reused.append(request)
    manager.prepare({"reason": "Inspect HEAD"}, command="git status", tool="shell_run")
    assert len(requests) == 1 and len(reused) == 1


def test_github_auth_is_explicit_account_authority_and_expires(access):
    manager, _, requests, events = access
    grant = manager.prepare(
        {"network": True, "github_auth": True},
        command="git fetch origin",
        tool="shell_run",
    )
    assert grant.settings.github_auth
    assert requests[0].authentication
    assert requests[0].metadata["access"] == "control"
    assert requests[0].metadata["allow_for_session_disabled"]
    assert "full authority" in json.loads(requests[0].preview)["github_auth"]
    assert "HTTPS" in events[0][1]["github_auth"]
    assert not manager.settings.github_auth
    assert not manager.prepare(
        None, command="git fetch origin", tool="shell_run"
    ).settings.github_auth
    with pytest.raises(ConfigError, match="cannot be retained"):
        manager._payload(grant)


@pytest.mark.parametrize(
    "proposal,command,tool",
    [
        ({"github_auth": True}, "git fetch origin", "shell_run"),
        ({"network": True, "github_auth": True}, "git fetch origin; evil", "shell_run"),
        ({"network": True, "github_auth": True}, "git log", "shell_run"),
        ({"network": True, "github_auth": True}, "git fetch origin", "shell_start"),
        ({"network": True, "github_auth": "yes"}, "git fetch origin", "shell_run"),
    ],
)
def test_invalid_github_auth_never_reaches_approval(access, proposal, command, tool):
    manager, _, requests, events = access
    with pytest.raises(ConfigError):
        manager.prepare(proposal, command=command, tool=tool)
    assert not requests and not events


def test_github_auth_cannot_be_retained_or_saved(access):
    manager, _, requests, events = access
    manager.events_since = lambda _: ([], 0)
    manager.access_store = SimpleNamespace(profile_name=lambda name: name, load=lambda: None)
    for extra in ({"scope": "turn"}, {"scope": "session"}, {"save_as": "auth"}):
        with pytest.raises(ConfigError, match="one operation|cannot be saved"):
            manager.prepare(
                {"network": True, "github_auth": True, **extra},
                command="git push origin HEAD",
                tool="shell_run",
            )
    assert not requests and not events


def test_windows_exact_ssh_files_are_reviewed_expire_and_check_identity(access):
    manager, extra, requests, _ = access
    key = extra / "synthetic-key"
    key.write_text("synthetic credential")
    grant = manager.prepare(
        {"network": True, "read_files": [str(key)]}, command="ssh host", tool="shell_run"
    )
    grant.check()
    assert grant.settings.additional_read_files == (str(key),)
    assert not grant.settings.windows_read_roots
    assert requests[0].authentication
    assert requests[0].metadata["allow_for_session_disabled"]
    assert not manager.prepare(
        None, command="next", tool="shell_run"
    ).settings.additional_read_files
    manager.events_since = lambda _: ([], 0)
    manager.access_store = SimpleNamespace(profile_name=lambda name: name, load=lambda: None)
    for more in ({"scope": "turn"}, {"scope": "session"}, {"save_as": "keys"}):
        with pytest.raises(ConfigError, match="one operation|cannot be saved"):
            manager.prepare(
                {"read_files": [str(key)], **more}, command="ssh host", tool="shell_run"
            )
    key.write_text("replaced credential")
    with pytest.raises(ConfigError, match="approved file changed"):
        grant.check()


@pytest.mark.parametrize(
    "baseline,proposal,expected",
    [
        ({}, {"network": True, "local_preview": True}, True),
        ({"network": "on"}, {"local_preview": True}, True),
        ({"preview_access": "local"}, {"network": True}, True),
        ({}, {"network_domains": ["example.com"], "local_preview": True}, False),
        ({}, {"network": True}, False),
    ],
)
def test_mac_native_trust_authority_is_visible_in_effective_approval(
    access, monkeypatch, baseline, proposal, expected
):
    manager, _, requests, _ = access
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="seatbelt"),
    )
    manager.settings = replace(manager.settings, backend="seatbelt", **baseline)
    manager.prepare(proposal, command="tool download", tool="shell_run")
    details = json.loads(requests[0].preview)
    assert bool(details["system_trust_authority"]) == expected
    assert ("own service, which can use the internet" in requests[0].reason) == expected


def test_turn_grants_reuse_only_access_and_expire_on_next_user_message(access):
    manager, extra, requests, _ = access
    store = SessionStore(
        enabled=False,
        sessions_dir=extra,
        session_id="turn",
        cwd=str(manager.root),
        repo_root=str(manager.root),
    )
    manager.events_since = store.events_since
    store.append("user_message", {"content": "Work with these assets"})
    grant = manager.prepare(
        {"scope": "turn", "network": True, "read_folders": [str(extra)]},
        command="first",
        tool="shell_run",
    )
    later = manager.prepare(None, command="second", tool="shell_run")
    assert later.settings == grant.settings and len(requests) == 1
    assert later.command is None and later.tool is None  # no action approval is cached
    store.append("user_message", {"content": "Now inspect only this project"})
    assert manager.prepare(None, command="third", tool="shell_run").settings is manager.settings


def test_turn_grant_rechecks_folder_identity(access):
    manager, extra, _, _ = access
    manager.events_since = lambda cursor: ([], cursor)
    manager.prepare(
        {"scope": "turn", "read_folders": [str(extra)]}, command="first", tool="shell_run"
    )
    extra.rename(extra.with_name("old-assets"))
    extra.mkdir()
    with pytest.raises(ConfigError, match="changed"):
        manager.prepare(None, command="second", tool="shell_run")
    assert manager.prepare(None, command="third", tool="shell_run").settings is manager.settings


def _turn_store(manager, extra):
    store = SessionStore(
        enabled=False,
        sessions_dir=extra,
        session_id="turn",
        cwd=str(manager.root),
        repo_root=str(manager.root),
    )
    manager.events_since = store.events_since
    store.append("user_message", {"content": "Summarize these assets"})
    return store


@pytest.mark.parametrize("backend", ["windows-mxc", "seatbelt"])
def test_file_tools_ask_once_per_turn_to_read_an_external_folder(access, monkeypatch, backend):
    manager, extra, requests, events = access
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend=backend),
    )
    manager.settings = replace(manager.settings, backend=backend)
    store = _turn_store(manager, extra)
    rechecked = []
    manager.validate_reuse = lambda request: rechecked.append(request)
    first = manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    assert first.path == str(extra) and len(requests) == 1
    # Whoever decides is told the real duration and its limits.
    assert requests[0].metadata["access"] == "read"
    assert "read files until your next message" in requests[0].reason
    scope = json.loads(requests[0].preview)["scope"]
    assert "until the next user message" in scope and "commands and writes get no access" in scope
    assert events[0][1]["scope"] == scope
    # Other files and listings under the approved folder are not asked again;
    # explicit ask/deny rules are still rechecked for each of them.
    assert manager.external_file_root("fs_read", {"path": str(extra / "b.txt")}) == first
    assert manager.external_file_root("fs_list", {"root_path": str(extra)}) == first
    assert len(requests) == 1 and len(rechecked) == 2
    assert rechecked[0].metadata == {"access": "read"} and rechecked[0].files == [str(extra)]
    # Commands inherit nothing from a remembered file read.
    assert manager.prepare(None, command="cat a.txt", tool="shell_run").settings is manager.settings
    # Reading never admits a write to the same folder, and a write is one operation.
    manager.external_file_root("fs_write", {"path": str(extra / "out.txt"), "content": "x"})
    assert len(requests) == 2 and requests[1].metadata["access"] == "write"
    assert "this step only" in requests[1].reason
    assert json.loads(requests[1].preview)["write_folders"] == [str(extra)]
    manager.external_file_root("fs_write", {"path": str(extra / "out.txt"), "content": "y"})
    assert len(requests) == 3
    # The next user message ends it.
    store.append("user_message", {"content": "Next task"})
    manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    assert len(requests) == 4


def test_a_second_external_folder_is_still_reviewed(access, tmp_path):
    manager, extra, requests, _ = access
    _turn_store(manager, extra)
    other = tmp_path / "other"
    other.mkdir()
    manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    manager.external_file_root("fs_read", {"path": str(other / "b.txt")})
    assert len(requests) == 2
    assert json.loads(requests[1].preview)["read_folders"] == [str(other)]
    manager.external_file_root("fs_read", {"path": str(extra / "c.txt")})
    manager.external_file_root("fs_read", {"path": str(other / "d.txt")})
    assert len(requests) == 2


def test_parent_of_an_approved_folder_is_still_reviewed(access):
    manager, extra, requests, _ = access
    _turn_store(manager, extra)
    nested = extra / "nested"
    nested.mkdir()
    manager.external_file_root("fs_read", {"path": str(nested / "a.txt")})
    manager.external_file_root("fs_read", {"path": str(nested / "deeper.txt")})
    assert len(requests) == 1
    manager.external_file_root("fs_read", {"path": str(extra / "sibling.txt")})
    assert len(requests) == 2 and json.loads(requests[1].preview)["read_folders"] == [str(extra)]


def test_file_reads_are_asked_each_time_without_a_turn_boundary(access):
    manager, extra, requests, _ = access
    assert manager.events_since is None
    manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    manager.external_file_root("fs_read", {"path": str(extra / "b.txt")})
    assert len(requests) == 2
    assert all("this step only" in request.reason for request in requests)


def test_declined_file_read_is_not_remembered(access):
    manager, extra, requests, events = access
    _turn_store(manager, extra)
    manager.approve = lambda req: requests.append(req) or ApprovalDecision(False)
    for _ in range(2):
        with pytest.raises(ApprovalDeclinedError):
            manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    assert len(requests) == 2 and not events


def test_replaced_folder_is_reviewed_again(access):
    manager, extra, requests, _ = access
    _turn_store(manager, extra)
    manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    extra.rename(extra.with_name("old-assets"))
    extra.mkdir()
    manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    assert len(requests) == 2


def test_remembered_file_read_still_obeys_permission_rules(access):
    manager, extra, requests, _ = access
    _turn_store(manager, extra)
    manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})

    def refuse(_):
        raise ApprovalDeclinedError("sandbox_access")

    manager.validate_reuse = refuse
    with pytest.raises(ApprovalDeclinedError):
        manager.external_file_root("fs_read", {"path": str(extra / "b.txt")})
    assert len(requests) == 1


def test_revoking_permissions_forgets_remembered_file_reads(access):
    manager, extra, requests, _ = access
    _turn_store(manager, extra)
    manager.access_store = SimpleNamespace(
        save=lambda *a: None, load=lambda *a: None, profiles=lambda: {}
    )
    manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    manager.manage({"action": "revoke"})
    manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    assert len(requests) == 2


@pytest.mark.parametrize(
    "proposal", [{"write_folders": "same"}, {"network": True}, {"scope": "turn"}, {}]
)
def test_only_plain_read_folders_can_be_remembered(access, proposal):
    manager, extra, requests, _ = access
    _turn_store(manager, extra)
    if proposal.get("write_folders") == "same":
        proposal = {"write_folders": [str(extra)]}
    with pytest.raises(ConfigError, match="Remembered file reads"):
        manager.prepare(
            {"read_folders": [str(extra)], **proposal} if proposal else {"network": True},
            command="fs_read {}",
            tool="fs_read",
            file_reads_for_turn=True,
        )
    assert not requests


def test_failed_grant_record_cannot_leave_turn_permissions(access):
    manager, extra, _, _ = access
    manager.events_since = lambda cursor: ([], cursor)

    def failed_record(*_):
        raise OSError("record unavailable")

    manager.record = failed_record
    with pytest.raises(OSError, match="record unavailable"):
        manager.prepare(
            {"scope": "turn", "read_folders": [str(extra)]}, command="first", tool="shell_run"
        )
    assert manager.prepare(None, command="next", tool="shell_run").settings is manager.settings


@pytest.mark.skipif(os.name == "nt", reason="Unix sockets")
@pytest.mark.parametrize("allow", [False, True])
def test_daemon_access_requires_person_and_expires_after_operation(access, monkeypatch, allow):
    manager, _, requests, events = access
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="seatbelt"),
    )
    reviewer, client, _ = _reviewer(manager.root, [], user_message="Inspect the local daemon")
    surface = _Surface(allow=allow)

    def approve(request):
        requests.append(request)
        return decide_action_approval(
            request,
            mode="auto",
            root=manager.root,
            surface=surface,
            can_ask_person=True,
            reviewer=reviewer,
        )

    manager.approve = approve
    with (
        tempfile.TemporaryDirectory(prefix="alysis-daemon-", dir="/tmp") as folder,
        socket.socket(socket.AF_UNIX) as server,
    ):
        path = Path(folder).resolve() / "daemon.sock"
        server.bind(str(path))
        proposal = {"unix_sockets": [str(path)]}
        if allow:
            grant = manager.prepare(proposal, command="docker version", tool="shell_run")
            assert grant.settings.unix_sockets == (str(path),)
            assert (
                manager.prepare(None, command="next", tool="shell_run").settings is manager.settings
            )
        else:
            with pytest.raises(ApprovalDeclinedError):
                manager.prepare(proposal, command="docker version", tool="shell_run")
            assert not events
        assert len(surface.requests) == 1 and not client.calls
        assert action_needs_person(requests[0], manager.root)
        assert requests[0].metadata["allow_for_session_disabled"] is True
        assert "beyond this sandbox" in json.loads(requests[0].preview)["daemon_authority"]
        manager.events_since = lambda cursor: ([], cursor)
        with pytest.raises(ConfigError, match="one approved operation"):
            manager.prepare(
                {**proposal, "scope": "turn"}, command="docker version", tool="shell_run"
            )
        assert len(surface.requests) == 1


@pytest.mark.parametrize("standing", ["deny", "ask_person"])
def test_combined_operation_approval_never_overrides_standing_rules(tmp_path, standing):
    surface = _Surface(allow=False, standing=StandingApproval(standing, "rule"))
    decision = decide_action_approval(
        ApprovalRequest("shell_run", "install", "npm install", command="npm install"),
        mode="auto",
        root=tmp_path,
        surface=surface,
        can_ask_person=True,
        operation_approved=True,
    )
    assert not decision.allow
    assert len(surface.requests) == (1 if standing == "ask_person" else 0)


def test_combined_approval_cannot_waive_mandatory_person(tmp_path):
    surface = _Surface(allow=False)
    decision = decide_action_approval(
        ApprovalRequest(
            "shell_run",
            "sensitive",
            "command",
            command="command",
            metadata={"mandatory_explicit_approval": True},
        ),
        mode="auto",
        root=tmp_path,
        surface=surface,
        can_ask_person=True,
        operation_approved=True,
    )
    assert not decision.allow and len(surface.requests) == 1


@pytest.mark.parametrize(
    "proposal",
    [
        {"network": "true"},
        {"network": 1},
        {"local_preview": 1},
        {"write_folders": "C:/"},
        {"read_folders": [1]},
        {"host": True},
        {"reason": "x" * 1001},
        [],
    ],
)
def test_malformed_requests_never_reach_review(access, proposal):
    manager, _extra, requests, _events = access
    with pytest.raises(ConfigError):
        manager.prepare(proposal, command="echo test", tool="shell_run")
    assert requests == []


@pytest.mark.parametrize("setting", [{"mode": "off"}, {"filesystem_access": "read-only"}])
def test_scope_cannot_weaken_host_policy(access, setting):
    manager, _, requests, _ = access
    manager.settings = replace(manager.settings, **setting)
    with pytest.raises(ConfigError):
        manager.prepare({"network": True}, command="echo test", tool="shell_run")
    assert not requests


def test_disabled_context_and_other_backend_fail_closed(access, monkeypatch):
    manager, _, requests, _ = access
    manager.enabled = False
    with pytest.raises(ConfigError):
        manager.prepare({"network": True}, command="echo test", tool="shell_run")
    manager.enabled = True
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="host"),
    )
    with pytest.raises(ConfigError, match="MXC"):
        manager.prepare({"network": True}, command="echo test", tool="shell_run")
    assert not requests


def test_deny_does_not_record_grant(access):
    manager, _, _, events = access
    manager.approve = lambda _: ApprovalDecision(False)
    with pytest.raises(ApprovalDeclinedError):
        manager.prepare({"network": True}, command="echo test", tool="shell_run")
    assert not events


def test_external_write_review_contains_exact_content_without_a_hidden_tail(access):
    manager, extra, requests, _ = access
    target = extra / "report.txt"
    from alysis_code.agent.tools_assembly import _SHELL_CANCELLATION_TOKEN_ARG

    # Interactive dispatch injects an object-keyed cancellation token. Review
    # only model-visible arguments, while leaving the token intact for dispatch.
    args = {
        "path": str(target),
        "content": "Reviewed content",
        _SHELL_CANCELLATION_TOKEN_ARG: object(),
        "_private_dispatch": object(),
    }
    manager.external_file_root("fs_write", args)
    assert _SHELL_CANCELLATION_TOKEN_ARG in args
    assert json.loads(requests[0].command.split(" ", 1)[1]) == {
        "path": str(target),
        "content": "Reviewed content",
    }
    requests.clear()
    long = {"path": str(target), "content": "報告\n" * 4_000 + "the last line"}
    manager.external_file_root("fs_write", long)
    assert json.loads(requests[0].command.split(" ", 1)[1]) == long
    requests.clear()
    # A command's own text keeps its limit: it isn't a file tool's exact call.
    with pytest.raises(ConfigError, match="reviewed in full"):
        manager.prepare(
            {"write_folders": [str(extra)]}, command="echo " + "x" * 4000, tool="shell_run"
        )
    assert not requests and not target.exists()


def test_folder_replacement_during_review_is_rejected(access):
    manager, extra, _, events = access

    def replace_folder(_):
        extra.rename(extra.with_name("original"))
        extra.mkdir()
        return ApprovalDecision(True)

    manager.approve = replace_folder
    with pytest.raises(ConfigError, match="changed"):
        manager.prepare({"write_folders": [str(extra)]}, command="echo test", tool="shell_run")
    assert not events


@pytest.mark.parametrize(
    "value", [str(Path.home()), str(Path.home().anchor), "relative", "C:/folder/../other"]
)
def test_broad_or_ambiguous_roots_rejected(value):
    with pytest.raises((ConfigError, FileNotFoundError)):
        directory_identity(value)


@pytest.mark.parametrize("folder", [".git", ".codex", ".github", ".agents", ".alysis"])
def test_metadata_cannot_be_rebased_as_an_ordinary_workspace(tmp_path, folder):
    target = tmp_path / folder / "nested"
    target.mkdir(parents=True)
    with pytest.raises(ConfigError, match="metadata cannot become permission roots"):
        directory_identity(str(target))


def test_private_state_and_runtime_cannot_be_granted(access):
    manager, extra, requests, _ = access
    manager.policy = HostFilePolicy((extra,), ())
    with pytest.raises(HostFilePolicyError):
        manager.prepare({"read_folders": [str(extra)]}, command="echo test", tool="shell_run")
    manager.policy = HostFilePolicy((), (extra,))
    with pytest.raises(HostFilePolicyError):
        manager.prepare({"write_folders": [str(extra)]}, command="echo test", tool="shell_run")
    assert not requests


def test_cannot_hide_unreviewed_command_tail(access):
    manager, _, requests, _ = access
    with pytest.raises(ConfigError, match="reviewed in full"):
        manager.prepare(
            {"network": True}, command="echo harmless" + " " * 4000 + "evil", tool="shell_run"
        )
    assert not requests


def test_external_file_grant_is_narrow_and_never_expands_common_ancestor(access):
    manager, extra, requests, _ = access
    identity = manager.external_file_root("fs_write", {"path": str(extra / "report.txt")})
    assert identity.path == str(extra)
    assert json.loads(requests[0].preview)["write_folders"] == [str(extra)]
    with pytest.raises(ConfigError, match="Cross-folder"):
        manager.external_file_root(
            "fs_copy",
            {"source_path": "in-project.txt", "destination_path": str(extra / "report.txt")},
        )


def test_only_typed_validated_requests_can_auto_review_external_paths(access):
    manager, extra, _, _ = access
    kwargs = dict(
        kind="sandbox_access",
        reason="test",
        preview="test",
        files=[str(extra / "file.txt")],
        metadata={"scope": "operation", "sandbox_access": True},
    )
    assert action_needs_person(ApprovalRequest(**kwargs), manager.root)
    assert not action_needs_person(SandboxAccessApproval(**kwargs), manager.root)
    assert action_needs_person(
        SandboxAccessApproval(**{**kwargs, "files": [str(extra / ".env")]}), manager.root
    )


@pytest.mark.parametrize("decision", ["allow", "deny"])
def test_scope_uses_real_reviewer_without_human_prompt(access, decision):
    manager, extra, _, _ = access
    reviewer, client, _ = _reviewer(
        manager.root,
        [{"decision": decision, "reason": "test"}],
        user_message=f"Read the report in {extra}",
    )
    surface = _Surface(allow=False)
    manager.approve = lambda req: decide_action_approval(
        req, mode="auto", root=manager.root, surface=surface, can_ask_person=True, reviewer=reviewer
    )
    if decision == "allow":
        manager.prepare({"read_folders": [str(extra)]}, command="Read report.txt", tool="fs_read")
    else:
        with pytest.raises(ApprovalReviewDeniedError):
            manager.prepare(
                {"read_folders": [str(extra)]}, command="Read report.txt", tool="fs_read"
            )
    assert not surface.requests and len(client.calls) == 1


def test_reviewer_is_asked_once_per_turn_for_reads_under_one_folder(access):
    manager, extra, _, _ = access
    allow = {"decision": "allow", "risk": "low", "reason": "The user asked for these files."}
    reviewer, client, store = _reviewer(
        manager.root, [allow, allow], user_message=f"Summarize the notes in {extra}"
    )
    manager.events_since = store.events_since
    surface = _Surface(allow=False)
    manager.approve = lambda req: decide_action_approval(
        req, mode="auto", root=manager.root, surface=surface, can_ask_person=True, reviewer=reviewer
    )
    for name in ("a.txt", "b.txt", "c.txt"):
        manager.external_file_root("fs_read", {"path": str(extra / name)})
    assert len(client.calls) == 1 and not surface.requests
    # The reviewed request states the duration it was approved for.
    assert "read files until your next message" in str(client.calls[0])
    store.append("user_message", {"content": "Thanks. Now check the project only."})
    manager.external_file_root("fs_read", {"path": str(extra / "a.txt")})
    assert len(client.calls) == 2 and not surface.requests


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS tool assembly")
def test_macos_file_tool_reads_one_review_per_turn_through_tool_assembly(access, monkeypatch):
    manager, extra, _, _ = access
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="seatbelt"),
    )
    monkeypatch.setattr(
        "alysis_code.contained_read_tools.ContainedReadTools.for_settings", lambda *a: None
    )
    allow = {"decision": "allow", "risk": "low", "reason": "The user asked for these files."}
    reviewer, client, store = _reviewer(
        manager.root, [allow, allow], user_message=f"Compare the two reports in {extra}"
    )
    surface = _Surface(allow=False)
    tools = build_tools(
        root=manager.root,
        console=Console(file=io.StringIO()),
        surface=surface,
        store=store,
        mode="auto",
        yes=False,
        shell_runner=HostShellRunner(),
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        approval_reviewer=reviewer,
        verification_enabled=False,
    )
    (extra / "first.txt").write_text("first report\n")
    (extra / "second.txt").write_text("second report\n")
    assert "first report" in str(tools["fs_read"].run({"path": str(extra / "first.txt")}))
    assert "second report" in str(tools["fs_read"].run({"path": str(extra / "second.txt")}))
    assert len(client.calls) == 1 and not surface.requests
    granted = [
        e["payload"] for e in store.events_snapshot() if e["type"] == "sandbox_access_granted"
    ]
    assert len(granted) == 1 and granted[0]["read_folders"] == [str(extra)]
    assert "until the next user message" in granted[0]["scope"]
    assert "commands and writes get no access" in granted[0]["scope"]
    store.append("user_message", {"content": "Read the first one again."})
    assert "first report" in str(tools["fs_read"].run({"path": str(extra / "first.txt")}))
    assert len(client.calls) == 2 and not surface.requests


@pytest.mark.skipif(os.name != "nt", reason="Native Windows tool assembly")
def test_shell_scoped_runner_never_changes_following_command(access, monkeypatch):
    manager, extra, _, _ = access
    reviewer, _, store = _reviewer(manager.root, [])
    captured = []
    baseline_runner = HostShellRunner()
    scoped_runner = HostShellRunner()
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.build_shell_runner_from_settings",
        lambda settings, *args, **kwargs: captured.append(settings) or scoped_runner,
    )
    monkeypatch.setattr("alysis_code.sandbox_runner.with_closed_stdin", lambda runner: runner)
    seen = []
    monkeypatch.setattr(
        "alysis_code.agent_loop.shell_run",
        lambda **kwargs: (
            seen.append(kwargs["runner"]) or {"exit_code": 0, "stdout": "ok", "stderr": ""}
        ),
    )
    tools = build_tools(
        root=manager.root,
        console=Console(file=io.StringIO()),
        surface=_Surface(),
        store=store,
        mode="auto",
        yes=False,
        shell_runner=baseline_runner,
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        approval_reviewer=reviewer,
        verification_enabled=False,
    )
    assert "permissions" in tools["shell_run"].parameters["properties"]
    permissions = tools["shell_run"].parameters["properties"]["permissions"]["properties"]
    assert permissions["scope"]["enum"] == ["operation", "turn", "session"]
    assert "profile" in permissions and "save_as" in permissions
    assert "network_domains" not in permissions and "unix_sockets" not in permissions
    # A commit needs none; what decides which programs a later Git runs does.
    assert "configuration, hooks, a rebase" in permissions["git_metadata"]["description"]
    assert "Windows: for one literal Git command" in permissions["git_metadata"]["description"]
    # Only shell_run sends a Git command to the Git job.
    background = tools["shell_background"].parameters["properties"]["permissions"]["properties"]
    assert "git_metadata" not in background and "network" in background
    assert "read_files" in permissions and "read_files" in background
    assert "sandbox_permissions" in tools
    assert tools["sandbox_permissions"].run({"action": "list"}) == {"session": None, "profiles": {}}
    tools["shell_run"].run({"cmd": "echo scoped", "permissions": {"network": True}})
    tools["shell_run"].run({"cmd": "echo ordinary"})
    assert seen == [scoped_runner, baseline_runner]
    assert len(captured) == 1 and captured[0].network == "on"


def _bridge_session(tmp_path: Path):
    from alysis_code.ide.event_stream import EventContext, EventSequencer, ProtocolEventSurface
    from alysis_code.ide.stdio_bridge import ArtifactStore, BridgeSession, StdioBridge

    bridge = StdioBridge(stdout=io.StringIO())
    session_id = "desktop-session"
    session = BridgeSession(
        session_id=session_id,
        root=tmp_path,
        mode="review",
        surface=ProtocolEventSurface(
            context=EventContext(session_id=session_id),
            emit=bridge._record_and_write_event,  # noqa: SLF001
            sequencer=EventSequencer(),
        ),
        agent_session=SimpleNamespace(close=lambda: None),
        artifact_store=ArtifactStore([]),
    )
    bridge._sessions[session_id] = session  # noqa: SLF001
    return bridge, session


def test_desktop_standing_rules_only_exempt_validated_folder_requests(tmp_path):
    bridge, session = _bridge_session(tmp_path)
    try:
        args = dict(
            kind="sandbox_access",
            reason="read requested folder",
            preview="read exact file",
            files=[str(tmp_path.parent / "outside-fixture" / "file.txt")],
        )
        assert bridge._standing_approval(session, ApprovalRequest(**args)).outcome == "ask_person"
        assert bridge._standing_approval(session, SandboxAccessApproval(**args)) is None
    finally:
        bridge.close()


@pytest.mark.skipif(os.name != "nt", reason="Windows assembly")
def test_external_read_and_edit_use_guarded_tools_and_keep_primary_root(access, monkeypatch):
    manager, extra, _, _ = access
    # Exercise host file admission, normal edit guards and path translation. Native
    # worker composition is tested separately against the actual helper.
    monkeypatch.setattr(
        "alysis_code.contained_read_tools.ContainedReadTools.for_settings", lambda *a: None
    )
    reviewer, client, store = _reviewer(manager.root, [])
    tools = build_tools(
        root=manager.root,
        console=Console(file=io.StringIO()),
        surface=_Surface(),
        store=store,
        mode="auto",
        yes=False,
        shell_runner=HostShellRunner(),
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        approval_reviewer=reviewer,
        verification_enabled=False,
    )
    target = extra / "report.txt"
    target.write_text("original report\n")
    result = tools["fs_read"].run({"path": str(target)})
    assert "original report" in str(result)
    assert result["path"] == str(target)
    result = tools["fs_edit"].run(
        {
            "path": str(target),
            "edits": [{"op": "replace_exact", "target": "original", "replacement": "updated"}],
        }
    )
    assert target.read_text() == "updated report\n"
    assert result["path"] == str(target)
    assert result["scoped_workspace"] == str(extra)
    assert not (manager.root / "report.txt").exists()
    assert len(client.calls) >= 2


@pytest.mark.parametrize("effect", ["deny", "ask"])
def test_scoped_external_review_preserves_explicit_permission_rules(tmp_path, effect):
    from alysis_code.permission_policy import PermissionPolicy, PermissionRequest

    policy = PermissionPolicy()
    rule = policy.grant(effect, tool_pattern="sandbox_access")
    request = PermissionRequest.create(
        "sandbox_access", paths=[str(tmp_path / "external")], workspace_root=tmp_path / "project"
    )
    result = policy.evaluate(request, review_external=True)
    assert result.decision.value == effect and result.matched_rule_id == rule.id


def test_scoped_review_preserves_global_external_deny_and_sensitive_override(tmp_path):
    from alysis_code.permission_policy import PermissionPolicy, PermissionRequest

    policy = PermissionPolicy(external_directory_override="deny")
    request = PermissionRequest.create(
        "sandbox_access", paths=[str(tmp_path / "external")], workspace_root=tmp_path / "project"
    )
    assert policy.evaluate(request, review_external=True).decision.value == "deny"
    sensitive = replace(request, sensitive=True)
    assert (
        PermissionPolicy().evaluate(sensitive, review_external=True).matched_rule_id
        == "override:sensitive"
    )


def test_scoped_background_keeps_owner_cleanup_and_does_not_modify_manager(tmp_path):
    from test_terminal_manager import DirectBlockingPopen, DirectModeRunner

    from alysis_code.terminal_manager import TerminalManager

    baseline = ShellSandboxSettings(background_kill_timeout_s=0.5)
    ordinary, scoped = (
        DirectModeRunner(DirectBlockingPopen()),
        DirectModeRunner(DirectBlockingPopen()),
    )
    manager = TerminalManager(runner=ordinary, settings=baseline)
    extra = tmp_path / "extra"
    extra.mkdir()
    project = tmp_path / "project"
    project.mkdir()
    try:
        identifier = manager.start(
            cmd="preview fixture",
            root=project,
            cwd=extra,
            scoped_runner=scoped,
            scoped_settings=replace(baseline, additional_workspace_roots=(str(extra),)),
        )
        assert scoped.popen.wait_called.wait(1)
        manager.kill(identifier)
        assert scoped.cleanup_calls == 1 and ordinary.cleanup_calls == 0
        with pytest.raises(ValueError, match="cwd escapes"):
            manager.start(cmd="later fixture", root=project, cwd=extra)
    finally:
        manager.shutdown_all()


def test_missing_optional_read_folder_does_not_discard_valid_grant(access):
    manager, extra, requests, _ = access
    absent = extra.with_name("not-created")
    grant = manager.prepare(
        {"read_folders": [str(extra), str(absent)]}, command="inspect", tool="shell_run"
    )
    assert grant.settings.windows_read_roots == (str(extra),)
    details = json.loads(requests[0].preview)
    assert details["missing_read_folders_not_granted"] == [str(absent)]
    absent.mkdir()
    assert str(absent) not in grant.settings.windows_read_roots
    assert not manager.settings.windows_read_roots


def test_missing_write_folder_requires_existing_parent(access):
    manager, extra, requests, _ = access
    with pytest.raises(ConfigError, match="existing parent"):
        manager.prepare(
            {"write_folders": [str(extra / "not-created")]},
            command="create",
            tool="shell_run",
        )
    assert not requests


def test_each_system_describes_the_git_permission_for_itself():
    """The text is part of every request, and macOS shows it on two tools."""
    from alysis_code.agent.scoped_access import PERMISSIONS_SCHEMA, git_metadata_description

    windows, macos = git_metadata_description("win32"), git_metadata_description("darwin")
    assert "Windows: for one literal Git command" in windows and "macOS" not in windows
    assert "configuration, hooks, a rebase" in windows
    assert "Windows" not in macos and "hooks" in macos and "A person approves" in macos
    assert len(macos) < len(windows)
    # Anywhere else the schema's own text, which names both systems.
    both = PERMISSIONS_SCHEMA["properties"]["git_metadata"]["description"]
    assert git_metadata_description("linux") == both and "macOS:" in both and "Windows:" in both


@pytest.mark.parametrize("shown_name", ["report.pdf", "Αναφορά 2026.pdf"])
def test_a_document_outside_the_project_is_read_with_one_request(access, monkeypatch, shown_name):
    import pypdfium2  # noqa: F401 - loads its library by the platform's name, faked below
    from PIL import Image
    from reportlab.pdfgen.canvas import Canvas

    manager, extra, _, _ = access
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="seatbelt"),
    )
    monkeypatch.setattr(
        "alysis_code.contained_read_tools.ContainedReadTools.for_settings", lambda *a: None
    )
    source = extra / shown_name
    canvas = Canvas(str(source))
    canvas.drawString(50, 700, "Total 42")
    canvas.showPage()
    canvas.showPage()  # an empty page, to be looked at
    canvas.save()
    Image.new("RGB", (8, 8)).save(extra / "photo.png")
    kept = sorted(path.name for path in extra.iterdir())
    allow = {"decision": "allow", "risk": "low", "reason": "The user asked for this file."}
    reviewer, client, store = _reviewer(
        manager.root, [allow, allow, allow], user_message=f"What is the total in {source}?"
    )
    tools = build_tools(
        root=manager.root,
        console=Console(file=io.StringIO()),
        surface=_Surface(allow=False),
        store=store,
        mode="auto",
        yes=False,
        shell_runner=HostShellRunner(),
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        approval_reviewer=reviewer,
        verification_enabled=False,
    )
    # The folder as a whole asks for that folder, not for the one around it.
    everything = tools["document_operation"].run({"action": "read", "source": str(extra)})
    assert everything["source"] == str(extra) and "Total 42" in everything["text"]
    result = tools["document_operation"].run({"action": "inspect", "source": str(source)})
    assert "Total 42" in result["pages"][0]["content"]
    assert result["source"] == str(source)
    assert result["look_at"] == [2]
    for asked in ({"path": str(extra / "photo.png")}, {"path": str(source), "page": 2}):
        assert "outside" not in str(tools["asset_view"].run(asked).get("error", ""))
    granted = [e for e in store.events_snapshot() if e["type"] == "sandbox_access_granted"]
    assert len(granted) == 1 and granted[0]["payload"]["read_folders"] == [str(extra)]
    # A finished document is checked where it was put, and only its preview is made here.
    checked = tools["artifact_check"].run({"path": str(source)})
    assert checked["path"] == str(source)
    assert checked["items"][0]["status"] == "passed"
    assert (manager.root / checked["preview"]["pages"][0]["image"]).is_file()
    # What a host asks for later is about its own workspace's files.
    check = next(tool for tool in tools.values() if tool.name == "artifact_check")
    assert check.metadata["artifact_reports"] == []
    assert len([e for e in store.events_snapshot() if e["type"] == "sandbox_access_granted"]) == 1
    # Its pages can go into a PDF of this task, together with another file from there.
    joined = tools["document_operation"].run(
        {
            "action": "create",
            "sources": [{"path": str(source), "pages": "1"}, {"path": str(extra / "photo.png")}],
            "output": "together.pdf",
        }
    )
    assert joined["page_count"] == 2 and joined["sources"][0]["path"] == str(source)
    assert len([e for e in store.events_snapshot() if e["type"] == "sandbox_access_granted"]) == 1
    # Reading a folder never lets a document be written there.
    (manager.root / "draft.md").write_text("# x\n", encoding="utf-8")
    wanted = extra / f"neu {shown_name}"
    with pytest.raises(ValueError, match="inside the workspace") as refused:
        tools["document_operation"].run(
            {
                "action": "create",
                "format": "pdf",
                "source": "draft.md",
                "output": str(wanted),
            }
        )
    # The refusal says how the file gets there, so that a task doesn't end with it.
    assert f"copy it to {wanted} with one shell_run and permissions.write_folders" in str(
        refused.value
    )
    assert json.dumps([str(extra)], ensure_ascii=False) in str(refused.value)
    assert sorted(path.name for path in extra.iterdir()) == kept


@pytest.mark.parametrize("file_name", ["Bericht – Größe.txt", "報告.txt"])
@pytest.mark.parametrize("standing", ["written", "failed", "untouched", "read_only", "unnamed"])
def test_a_command_that_writes_a_requested_outside_file_shows_it(
    access, monkeypatch, file_name, standing
):
    """A command stands in the task's folder and puts the result where the request wants it."""
    from alysis_code.agent.verification import TurnExecutionState, _record_tool_effect
    from tests.acceptance_declared import declared_contract

    manager, extra, _, _ = access
    this_system = sys.platform

    class Runner(HostShellRunner):
        """The command itself runs in the real shell of the system the test is on."""

        def run(self, **kwargs):
            with monkeypatch.context() as real:
                real.setattr(sys, "platform", this_system)
                return super().run(**kwargs)

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="seatbelt"),
    )
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.build_shell_runner_from_settings",
        lambda *a, **k: Runner(),
    )
    target = extra / file_name
    target.write_text("old", encoding="utf-8")
    contract = declared_contract(
        root=manager.root,
        instruction=f"Speichere das Ergebnis als {target}",
        roles={str(target): "required_output"},
    )
    state = TurnExecutionState(execution_requested=True, acceptance_contract=contract)
    allow = {"decision": "allow", "risk": "low", "reason": "The user asked for this file."}
    reviewer, _, store = _reviewer(manager.root, [allow] * 4, user_message=f"Save it as {target}")
    tools = build_tools(
        root=manager.root,
        console=Console(file=io.StringIO()),
        surface=_Surface(allow=True),
        store=store,
        mode="auto",
        yes=False,
        shell_runner=Runner(),
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        approval_reviewer=reviewer,
        verification_enabled=False,
        requested_outside_files=(lambda: []) if standing == "unnamed" else contract.outside_files,
    )
    (manager.root / "draft.txt").write_text("the new text", encoding="utf-8")
    # One command for every shell: what differs lies in the script it starts.
    (manager.root / "save.py").write_text(
        "import shutil, sys\n"
        f"shutil.copyfile('draft.txt', {str(target)!r})\n"
        f"sys.exit({3 if standing == 'failed' else 0})\n",
        encoding="utf-8",
    )
    command = "echo ok" if standing == "untouched" else f'"{sys.executable}" save.py'
    folders = "read_folders" if standing == "read_only" else "write_folders"
    args = {"cmd": command, "permissions": {folders: [str(extra)], "reason": "Save the result"}}
    result = tools["shell_run"].run(args)
    _record_tool_effect(
        root=manager.root,
        state=state,
        tool_name="shell_run",
        arguments=args,
        status="ok",
        result=result,
        known_verification_commands=[],
    )
    written = standing in {"written", "failed"}
    assert result.get("changed_requested_files") == (
        dict.fromkeys(contract.outside_files(), str(target)) if written else None
    )
    assert state.touched_external_paths == ({str(target)} if written else set())
    assessment = state.compute_expectation_assessment(enabled=True, turn_intent="execute")
    assert bool(assessment.confirmed) == written
    assert bool(assessment.unaddressed) == (not written)


def test_a_requested_outside_file_is_listed_once_however_the_request_spells_it(tmp_path):
    from alysis_code.agent.verification import TurnExecutionState, _record_tool_effect

    root, target = tmp_path / "project", tmp_path / "έξω" / "Größe.txt"
    root.mkdir()
    spelled = f"{tmp_path.as_posix()}//έξω/./Größe.txt"
    for exit_code in (0, 3):
        state = TurnExecutionState(execution_requested=True)
        _record_tool_effect(
            root=root,
            state=state,
            tool_name="shell_run",
            arguments={"cmd": "save"},
            status="ok",
            result={"exit_code": exit_code, "changed_requested_files": {spelled: str(target)}},
            known_verification_commands=[],
        )
        assert state.touched_external_paths == {str(target)}
        assert state.files_changed_this_turn() == [str(target)]


def test_a_document_in_a_folder_of_the_project_needs_no_request(access):
    from alysis_code.office.operations import run_operation
    from alysis_code.project_folders import folder_scope

    manager, extra, _, _ = access
    from docx import Document

    document = Document()
    document.add_paragraph("Καλημέρα")
    document.save(extra / "σημείωμα.docx")
    arguments = {"action": "inspect", "source": str(extra / "σημείωμα.docx")}
    with folder_scope(manager.root, [str(extra)]):
        result = run_operation(manager.root, arguments, read_guard=str, write_guard=str)
    assert "Καλημέρα" in str(result["content"])
    with pytest.raises(ValueError, match="inside the workspace"):
        run_operation(manager.root, arguments, read_guard=str, write_guard=str)


def test_the_reviewer_is_told_which_grants_never_reach_it(access, tmp_path):
    """The policy named grants that need a person and never said that the host asks for them, so
    a reviewer sent ordinary folder grants to the person as well."""
    from alysis_code.agent.approval_review import REVIEWER_SYSTEM_PROMPT

    manager, extra, requests, _ = access
    secret = tmp_path / "Schlüssel" / "Zugang.txt"
    secret.parent.mkdir()
    secret.write_text("x")
    manager.access_store = SandboxAccessStore(
        root=manager.root, session_id="one", settings=manager.settings
    )

    def needs_person(proposal):
        requests.clear()
        manager.prepare(proposal, command="copy", tool="shell_run")
        return action_needs_person(requests[0], manager.root)

    assert needs_person({"read_folders": [str(extra)], "save_as": "bilder"})
    assert needs_person({"read_files": [str(secret)]})
    assert not needs_person({"read_folders": [str(extra)]})
    assert not needs_person({"write_folders": [str(extra)]})
    assert "The host itself asks the person for those" in REVIEWER_SYSTEM_PROMPT
    assert "being a scoped grant is not by itself a reason to ask" in REVIEWER_SYSTEM_PROMPT


@pytest.mark.parametrize("name", ["report.docx", "Αναφορά 2026.docx"])
def test_reading_a_named_file_asks_for_the_folder_the_reviewer_is_told_is_covered(access, name):
    """The owner's rule: naming a file covers reading the folder that directly holds it, until
    the next message. The grant must be no wider than what the reviewer is told."""
    from alysis_code.agent.approval_review import REVIEWER_SYSTEM_PROMPT

    manager, extra, requests, _ = access
    manager.events_since = lambda cursor: ([], cursor)
    folder = extra / "Büro"
    folder.mkdir()
    (folder / name).write_bytes(b"x")
    manager.external_file_root("fs_read", {"path": str(folder / name)})
    asked = json.loads(requests[0].preview)
    assert asked["read_folders"] == [str(folder)]
    assert asked["write_folders"] == [] and asked["outbound_network"] is False
    assert "until the next user message" in asked["scope"]
    assert (
        "reading the folder that directly holds it, until their next message"
        in REVIEWER_SYSTEM_PROMPT
    )
    assert "A parent or another folder" in REVIEWER_SYSTEM_PROMPT


@pytest.mark.parametrize("folder", ["assets", "Λογιστικά 2026"])
def test_a_card_for_a_file_outside_the_project_names_that_file(
    access, monkeypatch, tmp_path, folder
):
    """A file tool works in the outside folder and names its files from there. The card then
    showed the project's file of that name, and an answer for the chat could count for it."""
    from alysis_code.approval_scope import (
        approval_dir_grant_candidate,
        approval_session_scope_for_request,
    )
    from alysis_code.ide.approval_binding import normalize_approval_action

    manager, _, _, _ = access
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="seatbelt"),
    )
    monkeypatch.setattr(
        "alysis_code.contained_read_tools.ContainedReadTools.for_settings", lambda *a: None
    )
    outside = tmp_path / folder
    (outside / "alt").mkdir(parents=True)
    names = [".env", "notes.txt", "alt/brief.txt"]
    (manager.root / "alt").mkdir()
    for name in names:
        (outside / name).write_text("KEY=1\n", encoding="utf-8")
        (manager.root / name).write_text("KEY=2\n", encoding="utf-8")
    surface = _Surface(allow=True)

    def tools(mode, answers=()):
        reviewer, client, store = _reviewer(manager.root, list(answers), user_message="Tidy up")
        # Outside folders can be asked for on Windows and macOS; the files are this system's.
        with monkeypatch.context() as patch:
            patch.setattr(sys, "platform", "darwin")
            made = build_tools(
                root=manager.root,
                console=Console(file=io.StringIO()),
                surface=surface,
                store=store,
                mode=mode,
                yes=False,
                shell_runner=HostShellRunner(),
                runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
                approval_reviewer=reviewer,
                verification_enabled=False,
            )
        return made, client

    review, _ = tools("review")
    review["fs_read"].run({"path": str(outside / ".env")})
    # A rule about writing or deleting keeps the step's own card beside the one for its folder.
    with monkeypatch.context() as patch:
        rule, own = StandingApproval("ask_person", "rule"), {"fs_write", "fs_delete"}
        patch.setattr(surface, "standing_approval", lambda r: rule if r.kind in own else None)
        review["fs_write"].run(
            {"path": str(outside / "notes.txt"), "content": "new", "force": True}
        )
        review["fs_delete"].run({"path": str(outside / "alt" / "brief.txt")})
    review["fs_delete"].run({"path": "alt/brief.txt"})
    cards = [request for request in surface.requests if request.kind != "sandbox_access"]
    assert [request.kind for request in cards] == ["fs_read", "fs_write", "fs_delete", "fs_delete"]
    for request, name in zip(cards, names, strict=False):
        assert request.files == [str(outside / name)]
        assert request.outside_folder == str((outside / name).parent)
        action = normalize_approval_action(request, project_root=manager.root)
        assert action["files"] == [str(outside / name)]
    assert f"path: {outside / '.env'} (environment_file)" in cards[0].preview
    # The same names in the project are other files, for a "for this chat" answer too.
    inside = cards[3]
    assert inside.outside_folder is None and inside.files == ["alt/brief.txt"]
    scopes = [approval_session_scope_for_request(request) for request in cards[2:]]
    assert all(scope.supported for scope in scopes) and scopes[0].key != scopes[1].key
    assert approval_dir_grant_candidate(cards[2]) is None
    assert approval_dir_grant_candidate(inside) == "alt/"

    # The reviewer hears which folder is the task's, and that this file isn't in it.
    allow = {"decision": "allow", "risk": "low", "reason": "The user asked for this."}
    auto, client = tools("auto", [allow, allow])
    auto["fs_delete"].run({"path": str(outside / "notes.txt")})
    seen = [json.loads(call[1]["content"])["action"] for call in client.calls]
    assert [action["tool"] for action in seen] == ["sandbox_access", "fs_delete"]
    for action in seen:
        assert action["workspace"] == str(manager.root)
        assert str(outside / "notes.txt") in action["files_outside_workspace"]
    assert not (outside / "notes.txt").exists() and (manager.root / "notes.txt").exists()


@pytest.mark.parametrize("name", ["assets", "Bücher"])
@pytest.mark.parametrize("tool", ["shell_run", "shell_background"])
@pytest.mark.parametrize("system", ["win32", "darwin"])
def test_nobody_is_asked_for_a_command_that_cannot_start_in_its_folder(
    access, monkeypatch, tmp_path, name, tool, system
):
    """A person allowed a command, it was refused for its folder in the same second, and the
    next try asked them again."""
    manager, _, _, _ = access
    outside = tmp_path / name
    outside.mkdir(exist_ok=True)
    surface = _Surface(allow=False)
    _, _, store = _reviewer(manager.root, [])
    terminals = TerminalManager(runner=HostShellRunner(), settings=ShellSandboxSettings())
    with monkeypatch.context() as patch:
        patch.setattr(sys, "platform", "darwin")
        tools = build_tools(
            root=manager.root,
            console=Console(file=io.StringIO()),
            surface=surface,
            store=store,
            mode="review",
            yes=False,
            shell_runner=HostShellRunner(),
            terminal_manager=terminals,
            runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
            verification_enabled=False,
        )
    monkeypatch.setattr(sys, "platform", system)
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="seatbelt" if system == "darwin" else "windows-mxc"),
    )

    def asked(cwd, **permissions):
        surface.requests.clear()
        arguments = {"cmd": "echo ok", "cwd": str(cwd), "permissions": permissions}
        with pytest.raises((AgentRuntimeError, ApprovalDeclinedError)) as stopped:
            tools[tool].run(arguments)
        refused = "Path escapes root (cwd)" in str(stopped.value)
        assert refused == (not surface.requests)
        return not refused

    # Windows starts a command only in a folder it may change; macOS also where it may read.
    assert asked(outside, read_folders=[str(outside)]) == (system == "darwin")
    assert asked(outside, write_folders=[str(outside)])
    assert asked(manager.root, read_folders=[str(outside)])
    assert not asked(tmp_path / "elsewhere", write_folders=[str(outside)])
