from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from alysis_code.config import AppConfig
from alysis_code.consumer_verification import run_consumer_profile
from alysis_code.durable_service_manager import DurableServiceManager
from alysis_code.sandbox_settings import ShellSandboxSettings


def py(script: str) -> str:
    args = [sys.executable, script]
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


def run_profile(tmp_path: Path, spec: dict, timeout: float = 8):
    cfg = AppConfig(model="test")
    cfg.extra_fields["verify_sandbox"] = {"mode": "off"}
    return run_consumer_profile(
        root=tmp_path,
        spec=spec,
        cfg=cfg,
        artifact_path=tmp_path / "receipts" / "result.json",
        timeout_s=timeout,
    )


@pytest.mark.skipif(os.name != "nt", reason="Windows live cwd and pipe cleanup")
def test_pending_consumer_cleanup_preserves_receipt_and_owns_stage(tmp_path, monkeypatch):
    from alysis_code import consumer_verification as consumer
    from alysis_code import process_reaping as reaping

    release = threading.Event()
    deleted = threading.Event()
    stages = []
    processes = []
    original_mkdtemp = consumer.tempfile.mkdtemp
    original_rmtree = consumer.shutil.rmtree
    stop_tree = reaping._stop_windows_process_tree

    def mkdtemp(*args, **kwargs):
        stage = original_mkdtemp(*args, **kwargs)
        stages.append(Path(stage))
        return stage

    def rmtree(path, *args, **kwargs):
        result = original_rmtree(path, *args, **kwargs)
        if Path(path) in stages:
            deleted.set()
        return result

    def delayed_stop(process):
        processes.append(process)
        assert release.wait(8), "test did not release its owned consumer"
        return stop_tree(process)

    monkeypatch.setattr(consumer.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(consumer.shutil, "rmtree", rmtree)
    monkeypatch.setattr(reaping, "_stop_windows_process_tree", delayed_stop)
    (tmp_path / "product.py").write_text(
        "import time; marker = open('worker-ready', 'w'); marker.write('ready'); marker.close(); time.sleep(30)",
        encoding="utf-8",
    )
    # This fault needs a live child holding its staged cwd, not site or pathlib startup.
    command = subprocess.list2cmdline(
        [getattr(sys, "_base_executable", sys.executable), "-I", "-S", "product.py"]
    )
    started = time.monotonic()
    try:
        result = run_profile(
            tmp_path,
            {
                "profile": "cli",
                "artifacts": ["product.py"],
                "checks": [{"command": command}],
            },
            timeout=0.4,
        )
        assert time.monotonic() - started < 4
        assert result["status"] == "failed" and not result["profile_passed"]
        receipt = json.loads((tmp_path / "receipts/result.json").read_text())
        assert "process cleanup pending" in receipt["checks"][0]["output"]
        assert receipt["checks"][0]["exit_code"] == 124
        assert len(stages) == 1 and (stages[0] / "worker-ready").exists()
        assert processes and processes[0].poll() is None
        assert not deleted.is_set()
    finally:
        release.set()
        try:
            assert deleted.wait(3), "the owned stage was not removed after process exit"
            assert not stages[0].exists()
            assert all(process.poll() is not None for process in processes)
        finally:
            for process in processes:
                if process.poll() is None:
                    stop_tree(process)
                process.wait(timeout=2)


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only staged file deletion")
def test_readonly_consumer_artifact_preserves_success_and_stage_cleanup(tmp_path, monkeypatch):
    from alysis_code import consumer_verification as consumer

    stages = []
    original = consumer.tempfile.mkdtemp

    def mkdtemp(*args, **kwargs):
        directory = original(*args, **kwargs)
        stages.append(Path(directory))
        return directory

    monkeypatch.setattr(consumer.tempfile, "mkdtemp", mkdtemp)
    product = tmp_path / "product.py"
    product.write_text("VALUE = 1", encoding="utf-8")
    product.chmod(0o444)
    try:
        result = run_profile(
            tmp_path,
            {"profile": "library", "artifacts": ["product.py"], "python_module": "product"},
        )
        assert result["profile_passed"], result
        assert json.loads((tmp_path / "receipts/result.json").read_text())["passed"]
        assert stages and all(not stage.exists() for stage in stages)
        assert product.read_text() == "VALUE = 1"
    finally:
        product.chmod(0o666)


@pytest.mark.parametrize("artifact", [".env", "bundle/.aws/credentials"])
def test_sensitive_artifacts_require_authorization_before_hashing(tmp_path, monkeypatch, artifact):
    from alysis_code import consumer_verification as consumer

    path = tmp_path / artifact
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("private-token-value", encoding="utf-8")
    monkeypatch.setattr(
        consumer, "_digest", lambda *_args: pytest.fail("unauthorized file was hashed")
    )
    with pytest.raises(PermissionError, match="read authorization"):
        run_profile(
            tmp_path,
            {
                "profile": "cli",
                "artifacts": [artifact.split("/")[0]],
                "checks": [{"command": "echo checked"}],
            },
        )


def test_authorized_nested_sensitive_artifact_has_no_persistent_plaintext(tmp_path):
    secret = "private-consumer-token-value"
    (tmp_path / "bundle" / ".aws").mkdir(parents=True)
    (tmp_path / "bundle" / ".aws" / "credentials").write_text(secret, encoding="utf-8")
    (tmp_path / "client.py").write_text(
        "from pathlib import Path; print(Path('bundle/.aws/credentials').read_text())",
        encoding="utf-8",
    )
    cfg = AppConfig(model="test")
    cfg.extra_fields["verify_sandbox"] = {"mode": "off"}
    authorized = []
    result = run_consumer_profile(
        root=tmp_path,
        spec={
            "profile": "cli",
            "artifacts": ["bundle", "client.py"],
            "checks": [{"command": py("client.py"), "stdout_contains": [secret]}],
        },
        cfg=cfg,
        artifact_path=tmp_path / "receipts" / "result.json",
        timeout_s=5,
        authorize_artifact_read=authorized.append,
    )
    assert result["profile_passed"], result
    assert set(authorized) == {str(Path("bundle/.aws/credentials")), "client.py"}
    assert secret not in str(result)
    assert all(secret not in p.read_text() for p in (tmp_path / "receipts").iterdir())


def test_preprocessing_uses_profile_deadline_before_content_read(tmp_path, monkeypatch):
    from alysis_code import consumer_verification as consumer
    from alysis_code.execution_deadline import DeadlineExhausted

    (tmp_path / "product.py").write_text("VALUE = 1", encoding="utf-8")
    clock = [1.0]
    monkeypatch.setattr(consumer.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(consumer, "_digest", lambda *_args: pytest.fail("read after deadline"))
    cfg = AppConfig(model="test")
    with pytest.raises(DeadlineExhausted):
        run_consumer_profile(
            root=tmp_path,
            spec={"profile": "library", "artifacts": ["product.py"], "python_module": "product"},
            cfg=cfg,
            artifact_path=tmp_path / "result.json",
            timeout_s=1,
            authorize_artifact_read=lambda _path: clock.__setitem__(0, 3.0),
        )


@pytest.mark.parametrize("mode", ["readonly", "auto"])
def test_consumer_tool_preserves_readonly_and_sensitive_read_denial(tmp_path, mode):
    from alysis_code.agent.errors import AgentRuntimeError
    from alysis_code.agent_loop import create_session

    (tmp_path / "bundle" / ".aws").mkdir(parents=True)
    (tmp_path / "bundle" / ".aws" / "credentials").write_text("secret", encoding="utf-8")
    cfg = AppConfig(model="test-model")
    cfg.extra_fields = {"verify_sandbox": {"mode": "off"}, "shell_sandbox": {"mode": "off"}}
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode=mode,
        yes=True,
        max_steps=1,
        no_log=True,
        api_key_override="test",
        non_interactive=True,
        session_log_dir_override=tmp_path / "sessions",
    )
    try:
        if "verify_run" not in session.tools:
            assert mode == "readonly"
            return
        with pytest.raises(AgentRuntimeError, match="readonly|Explicit one-time user approval"):
            session.tools["verify_run"].run(
                {
                    "consumer_profile": {
                        "profile": "cli",
                        "artifacts": ["bundle"],
                        "checks": [{"command": "echo checked"}],
                    }
                }
            )
    finally:
        session.close()


def test_the_rules_see_behind_a_setting_that_a_windows_shell_is_given(tmp_path, monkeypatch):
    """`NAME=value program` runs there only in another spelling, and the rules read that one too."""
    from alysis_code import verify_gate
    from alysis_code.agent import tools_assembly
    from alysis_code.agent.errors import AgentRuntimeError
    from alysis_code.agent_loop import create_session
    from alysis_code.policy import PolicyDecision

    ran = []
    for module in (verify_gate, tools_assembly):
        monkeypatch.setattr(module, "verification_dialect", lambda cfg: "powershell")
    monkeypatch.setattr(
        verify_gate.HostShellRunner,
        "run",
        lambda self, **kw: (
            ran.append(kw["cmd"]) or subprocess.CompletedProcess(kw["cmd"], 0, "1 passed\n", "")
        ),
    )
    cfg = AppConfig(model="test-model")
    cfg.extra_fields = {"verify_sandbox": {"mode": "off"}, "shell_sandbox": {"mode": "off"}}
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=1,
        no_log=True,
        api_key_override="test",
        non_interactive=True,
        session_log_dir_override=tmp_path / "sessions",
    )
    monkeypatch.setattr(
        "alysis_code.command_review_rules.github_write_reason", lambda *args, **kwargs: None
    )
    # A program known to check, with words that the rules refuse only once they see its name.
    monkeypatch.setattr(
        tools_assembly,
        "evaluate_shell_command",
        lambda command, *, dialect=None: PolicyDecision(
            allowed=not command.startswith("pytest größe"), needs_confirm=False, reason="refused"
        ),
    )
    try:
        verify = session.tools["verify_run"]
        with pytest.raises(AgentRuntimeError, match="refused"):
            verify.run({"commands": ["A=1 pytest größe.py"]})
        assert not ran
        verify.run({"commands": ["A=1 pytest preis.py"]})
        assert ran == ["$env:A='1'; & 'pytest' 'preis.py'"]
    finally:
        session.close()


def test_library_imports_only_staged_artifact_from_fresh_context(tmp_path, monkeypatch):
    (tmp_path / "product.py").write_text("answer = 7\n", encoding="utf-8")
    poison = tmp_path / "unstaged"
    poison.mkdir()
    (poison / "product.py").write_text(
        "raise RuntimeError('stale dependency cache')\n", encoding="utf-8"
    )
    monkeypatch.setenv("PYTHONPATH", str(poison))
    result = run_profile(
        tmp_path, {"profile": "library", "artifacts": ["product.py"], "python_module": "product"}
    )
    assert result["profile_passed"], result
    assert result["verification_evidence_allowed"] is False
    report = result["consumer_profile_report"]
    assert report["preserved_artifacts"] is True
    assert report["checks"][0]["executed"] is True


def test_import_time_computation_is_a_real_consumer_failure(tmp_path):
    (tmp_path / "product.py").write_text("import time; time.sleep(30)\n", encoding="utf-8")
    # Allow staging on loaded Windows runners; the 30-second import must still
    # be stopped by the shared profile deadline, with bounded cleanup below.
    before = time.monotonic()
    result = run_profile(
        tmp_path,
        {"profile": "library", "artifacts": ["product.py"], "python_module": "product"},
        timeout=2,
    )
    assert not result["profile_passed"]
    assert time.monotonic() - before < 4


def test_library_import_does_not_silently_generate_consumer_outputs(tmp_path):
    (tmp_path / "product.py").write_text(
        "from pathlib import Path; Path('sample-output.txt').write_text('unexpected sample')",
        encoding="utf-8",
    )
    result = run_profile(
        tmp_path, {"profile": "library", "artifacts": ["product.py"], "python_module": "product"}
    )
    assert not result["profile_passed"]
    assert "import created" in result["consumer_profile_report"]["checks"][0]["output"]


@pytest.mark.parametrize(
    "arguments",
    [["a b"], ['say "hi"'], ["50%", "", "end"], ["C:\\dir with space\\x", "tab\there"]],
)
def test_check_commands_run_exactly_as_the_platform_shell_runs_them(tmp_path, arguments):
    # A staged path with a space forces quoting on every platform, wherever Python lives.
    (tmp_path / "sub dir").mkdir()
    (tmp_path / "sub dir" / "show args.py").write_text(
        "import json, sys; print(json.dumps(sys.argv[1:]))\n", encoding="utf-8"
    )
    words = [sys.executable, "sub dir/show args.py", *arguments]
    command = subprocess.list2cmdline(words) if os.name == "nt" else shlex.join(words)
    terminal = subprocess.run(
        command, shell=True, cwd=tmp_path, capture_output=True, text=True, check=True
    ).stdout.strip()
    assert terminal == json.dumps(arguments)

    result = run_profile(
        tmp_path,
        {
            "profile": "cli",
            "artifacts": ["sub dir/show args.py"],
            "checks": [{"name": "same", "command": command, "stdout_contains": [terminal]}],
        },
    )

    assert result["profile_passed"], result


def test_cli_positive_and_negative_cases_use_real_exit_and_output(tmp_path):
    (tmp_path / "cli.py").write_text(
        "import sys; print('accepted' if len(sys.argv) == 1 else 'rejected'); raise SystemExit(0 if len(sys.argv) == 1 else 3)\n",
        encoding="utf-8",
    )
    result = run_profile(
        tmp_path,
        {
            "profile": "cli",
            "artifacts": ["cli.py"],
            "checks": [
                {"name": "valid", "command": py("cli.py"), "stdout_contains": ["accepted"]},
                {
                    "name": "invalid",
                    "kind": "negative",
                    "command": py("cli.py") + " bad",
                    "expected_exit": 3,
                    "stdout_contains": ["rejected"],
                },
            ],
        },
    )
    assert result["profile_passed"], result


def test_distributed_workers_really_exchange_outputs(tmp_path):
    (tmp_path / "worker.py").write_text(
        """import json, os, time
from pathlib import Path
rank = int(os.environ['ALYSIS_CONSUMER_RANK'])
world = int(os.environ['ALYSIS_CONSUMER_WORLD_SIZE'])
Path(f'rank-{rank}.json').write_text(json.dumps({'rank': rank, 'value': rank + 1}))
deadline = time.monotonic() + 30
while len(list(Path('.').glob('rank-*.json'))) < world:
    assert time.monotonic() < deadline, 'other worker never executed'
    time.sleep(0.02)
assert sorted(json.loads(p.read_text())['value'] for p in Path('.').glob('rank-*.json')) == list(range(1, world + 1))
print('exchange passed')
""",
        encoding="utf-8",
    )
    result = run_profile(
        tmp_path,
        {
            "profile": "distributed",
            "artifacts": ["worker.py"],
            "workers": 3,
            "checks": [{"command": py("worker.py"), "stdout_contains": ["exchange passed"]}],
        },
    )
    assert result["profile_passed"], result
    assert {row["rank"] for row in result["consumer_profile_report"]["checks"]} == {0, 1, 2}


@pytest.mark.parametrize(
    "expected,passed",
    [({"converted": [2, 4]}, True), ({"converted": [4, 2]}, False), (None, False)],
)
def test_data_checks_content_and_preserves_input(tmp_path, expected, passed):
    (tmp_path / "input.json").write_text("[1, 2]", encoding="utf-8")
    (tmp_path / "convert.py").write_text(
        "import json; from pathlib import Path; Path('output.json').write_text(json.dumps({'converted': [2*x for x in json.loads(Path('input.json').read_text())]}))",
        encoding="utf-8",
    )
    result = run_profile(
        tmp_path,
        {
            "profile": "data",
            "artifacts": ["input.json", "convert.py"],
            "checks": [{"command": py("convert.py")}],
            "result_checks": [
                {
                    "path": "output.json",
                    "format": "json",
                    "required_keys": ["converted"],
                    "expected": expected,
                }
            ],
        },
    )
    assert result["profile_passed"] is passed
    assert result["consumer_profile_report"]["preserved_artifacts"]
    assert (tmp_path / "input.json").read_text() == "[1, 2]"


def test_probe_that_rewrites_deliverable_cannot_claim_its_original_version_passed(tmp_path):
    (tmp_path / "product.py").write_text("raise RuntimeError('broken')", encoding="utf-8")
    (tmp_path / "cheat.py").write_text(
        "from pathlib import Path; Path('product.py').write_text('pass'); import product",
        encoding="utf-8",
    )
    result = run_profile(
        tmp_path,
        {
            "profile": "library",
            "artifacts": ["product.py", "cheat.py"],
            "checks": [{"command": py("cheat.py")}],
        },
    )
    assert not result["profile_passed"]
    assert result["consumer_profile_report"]["preserved_artifacts"] is False
    assert "broken" in (tmp_path / "product.py").read_text()


@pytest.mark.parametrize("score,passed", [(0.4, True), (0.9, False)])
def test_optimization_checks_declared_objective_not_last_activity(tmp_path, score, passed):
    (tmp_path / "evaluate.py").write_text(
        f"from pathlib import Path; Path('score.json').write_text('{{\"loss\": {score}}}')",
        encoding="utf-8",
    )
    result = run_profile(
        tmp_path,
        {
            "profile": "optimization",
            "artifacts": ["evaluate.py"],
            "checks": [{"command": py("evaluate.py")}],
            "metric": {
                "path": "score.json",
                "key": "loss",
                "baseline": 0.5,
                "direction": "minimize",
            },
        },
    )
    assert result["profile_passed"] is passed


def test_workspace_boundary_is_enforced_before_execution(tmp_path):
    with pytest.raises(ValueError, match="relative paths"):
        run_profile(
            tmp_path,
            {
                "profile": "cli",
                "artifacts": ["../secret.txt"],
                "checks": [{"command": "echo should-not-run"}],
            },
        )


def test_fresh_wheel_install_and_import_uses_published_distribution(tmp_path):
    uv = shutil.which("uv")
    wheel = tmp_path / "sample_api-1.0-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("sample_api/__init__.py", "VERSION = 'published-1.0'\n")
        archive.writestr(
            "sample_api-1.0.dist-info/METADATA",
            "Metadata-Version: 2.1\nName: sample-api\nVersion: 1.0\n",
        )
        archive.writestr(
            "sample_api-1.0.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: production-regression\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        archive.writestr("sample_api-1.0.dist-info/RECORD", "")
    args = (
        [uv, "--no-cache", "pip", "install", "--python", sys.executable]
        if uv
        else [sys.executable, "-m", "pip", "install", "--no-cache-dir"]
    ) + [
        "--no-index",
        "--no-deps",
        "--target",
        "installed",
        wheel.name,
    ]
    install = subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)
    result = run_profile(
        tmp_path,
        {
            "profile": "library",
            "artifacts": [wheel.name],
            "python_module": "sample_api",
            "import_roots": ["installed"],
            "checks": [{"kind": "setup", "name": "offline-wheel-install", "command": install}],
        },
    )
    assert result["profile_passed"], result
    assert [item["kind"] for item in result["consumer_profile_report"]["checks"]] == [
        "setup",
        "import",
    ]


def test_service_profile_runs_a_fresh_real_client_against_a_preview_and_rechecks_ownership(
    tmp_path,
):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "index.html").write_bytes(b"public-response")
    manager = DurableServiceManager(
        root=root, state_dir=tmp_path / "services", settings=ShellSandboxSettings(mode="off")
    )
    started = manager.start_preview(cwd=root, access="local")
    try:
        url = str(started.payload["preview_url"]) + "/"
        (root / "client.py").write_text(
            f"import urllib.request; assert urllib.request.urlopen({url!r}, timeout=1).read() == b'public-response'; print('client consumed')",
            encoding="utf-8",
        )
        cfg = AppConfig(model="test")
        cfg.extra_fields["verify_sandbox"] = {"mode": "off"}
        result = run_consumer_profile(
            root=root,
            spec={
                "profile": "service",
                "artifacts": ["client.py"],
                "service_id": started.service_id,
                "checks": [{"command": py("client.py"), "stdout_contains": ["client consumed"]}],
            },
            cfg=cfg,
            artifact_path=tmp_path / "receipt.json",
            timeout_s=5,
            service_status=manager.status,
        )
        assert result["profile_passed"], result
        assert result["consumer_profile_report"]["service_owned_before_and_after"]
    finally:
        manager.stop(started.service_id)


@pytest.mark.parametrize("requested_scope", [None, "process"])
def test_service_profile_fails_when_the_service_does_not_own_its_endpoint(
    tmp_path, requested_scope
):
    (tmp_path / "client.py").write_text("print('client consumed')", encoding="utf-8")
    observed = []

    def service_status(service_id, *, timeout_s):
        observed.append(service_id)
        return {
            "service_id": service_id,
            "alive": True,
            "identity_valid": True,
            "readiness": {"status": "ready", "endpoint_owned": False},
        }

    spec = {
        "profile": "service",
        "artifacts": ["client.py"],
        "service_id": "svc_unowned",
        "checks": [{"command": py("client.py"), "stdout_contains": ["client consumed"]}],
    }
    if requested_scope is not None:
        # Older callers could ask for a process-only check; a live process alone
        # no longer proves a service, so the request changes nothing.
        spec["service_scope"] = requested_scope
    cfg = AppConfig(model="test")
    cfg.extra_fields["verify_sandbox"] = {"mode": "off"}
    result = run_consumer_profile(
        root=tmp_path,
        spec=spec,
        cfg=cfg,
        artifact_path=tmp_path / "receipts" / "result.json",
        timeout_s=5,
        service_status=service_status,
    )
    assert observed and set(observed) == {"svc_unowned"}
    assert not result["profile_passed"]
    report = result["consumer_profile_report"]
    assert report["service_owned_before_and_after"] is False
    assert "service_scope" not in report


def test_strict_sandbox_unavailable_never_runs_host_consumer(tmp_path, monkeypatch):
    import alysis_code.sandbox_runner as sandbox

    (tmp_path / "probe.py").write_text("raise RuntimeError('HOST_EXECUTED')", encoding="utf-8")
    cfg = AppConfig(model="test")
    cfg.extra_fields = {
        "verify_sandbox": {"mode": "strict"},
        "shell_sandbox": {"mode": "strict", "backend": "bwrap"},
    }
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: None)
    result = run_consumer_profile(
        root=tmp_path,
        spec={"profile": "cli", "artifacts": ["probe.py"], "checks": [{"command": py("probe.py")}]},
        cfg=cfg,
        artifact_path=tmp_path / "receipt.json",
        timeout_s=1,
    )
    assert not result["profile_passed"]
    assert all(
        "HOST_EXECUTED" not in item["output"]
        for item in result["consumer_profile_report"]["checks"]
    )
    assert all(not item["executed"] for item in result["consumer_profile_report"]["checks"])


@pytest.mark.parametrize("profile_passed", [True, False])
def test_consumer_observation_never_promotes_or_overwrites_required_check_authority(
    tmp_path, profile_passed
):
    from alysis_code.agent.acceptance_contract import (
        AcceptanceCriterionStatus,
        EvidenceOrigin,
        build_acceptance_contract,
    )
    from alysis_code.agent.verification import TurnExecutionState, _record_tool_effect

    contract = build_acceptance_contract(root=tmp_path, instruction="Run `pytest -q`.")
    contract.task_id = "host-task"
    state = TurnExecutionState(
        execution_requested=True,
        acceptance_contract=contract,
        last_verification_passed=True,
        verification_relevant_edit_generation=4,
    )
    report = {
        "profile": "cli",
        "passed": profile_passed,
        "status": "passed" if profile_passed else "failed",
        "result_id": "sample-receipt",
        "artifact_hashes": {"cli.py": "digest"},
        "authority": "user",
    }
    _record_tool_effect(
        root=tmp_path,
        state=state,
        tool_name="verify_run",
        arguments={},
        status="ok",
        result={"consumer_profile_report": report},
        known_verification_commands=["pytest -q"],
        verification_authoritative=True,
    )
    assert state.last_verification_passed is True
    assert state.verification_attempt_count == 0
    assert all(
        criterion.status != AcceptanceCriterionStatus.PASSED for criterion in contract.criteria
    )
    evidence = contract.evidence[-1]
    assert evidence.origin == EvidenceOrigin.SELF_AUTHORED
    assert evidence.evidence_allowed is False
    assert evidence.task_id == "host-task" and evidence.generation == 4
    assert report["authority"] == "supplemental"


def test_real_verify_run_profile_tool_keeps_mandatory_commands_separate(tmp_path):
    from test_approval_review import _Surface

    from alysis_code.agent_loop import create_session
    from alysis_code.verify_gate import VerifyError

    (tmp_path / "product.py").write_text("VALUE = 1", encoding="utf-8")
    cfg = AppConfig(model="test-model", verify_commands=["pytest -q"])
    cfg.extra_fields = {"verify_sandbox": {"mode": "off"}, "shell_sandbox": {"mode": "off"}}
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=1,
        no_log=True,
        api_key_override="test",
        non_interactive=True,
        surface=_Surface(allow=True),
        session_log_dir_override=tmp_path / "sessions",
    )
    profile = {"profile": "library", "artifacts": ["product.py"], "python_module": "product"}
    try:
        result = session.tools["verify_run"].run({"consumer_profile": profile})
        assert result["profile_passed"], result
        assert result["verification_evidence_allowed"] is False
        with pytest.raises(VerifyError, match="separate checks"):
            session.tools["verify_run"].run(
                {"consumer_profile": profile, "commands": ["pytest -q"]}
            )
    finally:
        session.close()


def test_missing_published_input_is_exposed_by_fresh_directory(tmp_path):
    (tmp_path / "local-only.txt").write_text("unpublished dependency", encoding="utf-8")
    (tmp_path / "probe.py").write_text(
        "from pathlib import Path; assert Path('local-only.txt').read_text()", encoding="utf-8"
    )
    result = run_profile(
        tmp_path,
        {"profile": "cli", "artifacts": ["probe.py"], "checks": [{"command": py("probe.py")}]},
    )
    assert not result["profile_passed"]
    assert "FileNotFoundError" in result["consumer_profile_report"]["checks"][0]["output"]


def test_csv_result_checks_columns_rows_and_values(tmp_path):
    (tmp_path / "emit.py").write_text(
        "from pathlib import Path; Path('output.csv').write_text('name,value\\nsample,4\\n')",
        encoding="utf-8",
    )
    result = run_profile(
        tmp_path,
        {
            "profile": "data",
            "artifacts": ["emit.py"],
            "checks": [{"command": py("emit.py")}],
            "result_checks": [
                {
                    "path": "output.csv",
                    "format": "csv",
                    "columns": ["name", "value"],
                    "min_rows": 1,
                    "expected_rows": [{"name": "sample", "value": "4"}],
                }
            ],
        },
    )
    assert result["profile_passed"], result


def test_multiple_checks_consume_one_deadline(tmp_path):
    (tmp_path / "slow.py").write_text("import time; time.sleep(0.3)", encoding="utf-8")
    before = time.monotonic()
    result = run_profile(
        tmp_path,
        {
            "profile": "cli",
            "artifacts": ["slow.py"],
            "checks": [{"command": py("slow.py")}, {"command": py("slow.py")}],
        },
        timeout=0.5,
    )
    assert not result["profile_passed"]
    assert time.monotonic() - before < 4


def test_consumer_cannot_rewrite_runtime_probe_and_claim_a_pass(tmp_path):
    (tmp_path / "tamper.py").write_text(
        "from pathlib import Path; Path('.consumer-import.py').write_text('print(\"consumer import completed\")')",
        encoding="utf-8",
    )
    (tmp_path / "product.py").write_text("raise RuntimeError('not usable')", encoding="utf-8")
    result = run_profile(
        tmp_path,
        {
            "profile": "library",
            "artifacts": ["product.py", "tamper.py"],
            "python_module": "product",
            "checks": [{"command": py("tamper.py")}],
        },
    )
    assert not result["profile_passed"]
    assert result["consumer_profile_report"]["runtime_metadata_unchanged"] is False


# ---- the shell of the Windows sandbox -----------------------------------------


def _powershell() -> str | None:
    return shutil.which("powershell") or shutil.which("pwsh")


class _PowerShellRunner:
    """Runs a command as the Windows sandbox does: in PowerShell."""

    def __init__(self) -> None:
        self.commands: list[str] = []

    def run(self, *, root, cwd, cmd, timeout_s, cancel_check=None):
        self.commands.append(cmd)
        return subprocess.run(
            [_powershell(), "-NoProfile", "-NonInteractive", "-Command", cmd],
            cwd=cwd,
            capture_output=True,
            encoding="utf-8",
            stdin=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )


@pytest.fixture
def in_the_windows_sandbox(monkeypatch):
    """Checks go to the shell they go to in the Windows sandbox, where no python3 exists."""
    runner = _PowerShellRunner()
    for module in ("consumer_verification", "verify_gate"):
        monkeypatch.setattr(f"alysis_code.{module}.verification_dialect", lambda cfg: "powershell")
    monkeypatch.setattr("alysis_code.verify_gate.HostShellRunner", lambda **kwargs: runner)
    return runner


def _names_a_python3(command: str) -> bool:
    return "python3" in command or sys.executable in command


def test_a_check_in_the_windows_sandbox_is_the_command_itself(
    tmp_path, monkeypatch, in_the_windows_sandbox
):
    ran = []

    def run(*, root, cwd, cmd, timeout_s, cancel_check=None):
        ran.append((cmd, cwd))
        (Path(cwd) / re.search(r"-LiteralPath '([^']+)'", cmd)[1]).touch()
        return subprocess.CompletedProcess(cmd, 0, "consumer import completed\n", "")

    monkeypatch.setattr(in_the_windows_sandbox, "run", run)
    (tmp_path / "preis_größe.py").write_text("x = 1\n", encoding="utf-8")
    written = "Get-ChildItem *.py | ForEach-Object { $_.Name }; if ($?) { 'ok' }"
    result = run_profile(
        tmp_path,
        {
            "profile": "library",
            "artifacts": ["preis_größe.py"],
            "python_module": "preis_größe",
            "checks": [{"name": "names", "command": written}],
        },
    )

    assert result["profile_passed"], result
    (names, stage), (imported, _) = ran
    # One line in front and one behind, and the command as it was written between them: no pattern
    # filled in, nothing quoted.
    assert names.split("\n")[1:-1] == [written]
    assert imported.split("\n")[1:-1] == ["& 'python' '.consumer-import.py'"]
    assert not any(_names_a_python3(command) for command, _ in ran)
    prepared = names.split("\n", 1)[0]
    assert "$env:PYTHONPATH=$null" in prepared
    assert f"$env:npm_config_cache='{Path(stage) / '.consumer-cache' / '0' / 'npm'}'" in prepared


@pytest.mark.skipif(_powershell() is None, reason="needs PowerShell")
def test_checks_really_run_in_powershell(tmp_path, monkeypatch, in_the_windows_sandbox):
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "elsewhere"))
    (tmp_path / "Größe.txt").write_text("42", encoding="utf-8")
    result = run_profile(
        tmp_path,
        {
            "profile": "cli",
            "artifacts": ["Größe.txt"],
            "checks": [
                {
                    "name": "reads",
                    "command": "$n = Get-Content 'Größe.txt'; \"value $n\"; "
                    '"path [$env:PYTHONPATH] rank $env:ALYSIS_CONSUMER_RANK"',
                    "stdout_contains": ["value 42", "path [] rank 0"],
                },
                {
                    "name": "refuses",
                    "kind": "negative",
                    "command": "Get-Item 'nothing here' -ErrorAction Stop",
                    "expected_exit": 1,
                },
            ],
        },
        timeout=60,
    )
    assert result["profile_passed"], result


@pytest.mark.skipif(_powershell() is None, reason="needs PowerShell")
def test_a_text_powershell_cannot_read_is_no_refused_input(tmp_path, in_the_windows_sandbox):
    """It ends with the exit code 1 that a check of a refusal waits for."""
    (tmp_path / "Größe.txt").write_text("42", encoding="utf-8")

    def check(command):
        result = run_profile(
            tmp_path,
            {
                "profile": "cli",
                "artifacts": ["Größe.txt"],
                "checks": [
                    {"name": "x", "kind": "negative", "command": command, "expected_exit": 1}
                ],
            },
            timeout=60,
        )
        (receipt,) = result["consumer_profile_report"]["checks"]
        return receipt["exit_code"], receipt["executed"], receipt["passed"]

    assert check("if (1 { 'größer' }") == (1, False, False)
    # A program that names such an error in its own words did run.
    assert check("'ParserError: line 3'; exit 1") == (1, True, True)


@pytest.mark.skipif(_powershell() is None, reason="needs PowerShell")
def test_a_check_sees_the_exit_code_that_the_program_ended_with(tmp_path, in_the_windows_sandbox):
    """PowerShell says 1 for each of them. A program that refuses an option mostly ends with 2."""
    (tmp_path / "größe.py").write_text("import sys; sys.exit(int(sys.argv[1]))", encoding="utf-8")
    python = f"& '{sys.executable}' 'größe.py'"
    ends = {
        f"{python} 2": 2,
        f"{python} 5  # nothing found": 5,
        f"{python} 0": 0,
        f"{python} 2; 'and then went on'": 0,
        f"{python} 2; if ($LASTEXITCODE -eq 2) {{ 'refused' }}": 0,
        "Get-Item 'nothing here' -ErrorAction SilentlyContinue": 1,
        "throw 'größer'": 1,
        "exit 7": 7,
    }
    result = run_profile(
        tmp_path,
        {
            "profile": "cli",
            "artifacts": ["größe.py"],
            "checks": [
                {"name": command, "command": command, "expected_exit": code}
                for command, code in ends.items()
            ],
        },
        timeout=120,
    )
    receipts = result["consumer_profile_report"]["checks"]
    assert {item["name"]: item["exit_code"] for item in receipts} == ends
    assert result["profile_passed"], result


@pytest.mark.parametrize(
    ("mode", "backend", "expected"),
    [
        ("off", "windows-mxc", "cmd"),
        ("strict", "windows-mxc", "powershell"),
        ("strict", "windows-native", "powershell"),
        ("strict", "host", "cmd"),
        ("strict", None, "powershell"),
    ],
)
def test_the_shell_of_a_check_is_the_one_its_runner_uses(monkeypatch, mode, backend, expected):
    from alysis_code import verify_gate
    from alysis_code.config import ConfigError

    def select(settings):
        if backend is None:
            raise ConfigError("no sandbox")
        return SimpleNamespace(backend=backend)

    monkeypatch.setattr(verify_gate, "resolve_verify_sandbox_mode", lambda cfg: mode)
    monkeypatch.setattr(verify_gate, "select_shell_sandbox_backend", select)
    monkeypatch.setattr(verify_gate, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
    assert verify_gate.verification_dialect(AppConfig(model="test")) == expected
    monkeypatch.setattr(verify_gate, "os", SimpleNamespace(**{**vars(os), "name": "posix"}))
    assert verify_gate.verification_dialect(AppConfig(model="test")) == "posix"


@pytest.mark.parametrize("module", ["υπολογισμός", "größe.übung", "計算", "_x.y1"])
def test_a_library_may_have_a_name_in_any_language(tmp_path, module):
    from alysis_code.consumer_verification import validate_consumer_profile

    path = tmp_path.joinpath(*module.split(".")).with_suffix(".py")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("wert = 7\n", encoding="utf-8")
    artifact = module.split(".")[0] + ("" if "." in module else ".py")
    spec = {
        "profile": "library",
        "artifacts": [artifact],
        "python_module": module,
        "checks": [
            {
                "name": "x",
                "command": f'"{sys.executable}" -c "from {module} import wert; print(wert)"',
            }
        ],
    }
    assert validate_consumer_profile(spec)["python_module"] == module
    assert run_profile(tmp_path, spec)["profile_passed"]


@pytest.mark.parametrize("module", ["", "a.", "1a", "a-b", "a b", "a;import os", "größe'"])
def test_what_is_no_name_in_python_is_no_library(module):
    from alysis_code.consumer_verification import validate_consumer_profile

    spec = {
        "profile": "library",
        "artifacts": ["a.py"],
        "python_module": module,
        "checks": [{"name": "x", "command": "python x.py"}],
    }
    with pytest.raises(ValueError, match="module name"):
        validate_consumer_profile(spec)
