from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _controlled_qualification(tmp_path, monkeypatch):
    from scripts.qa import qualify_production_reliability as qualification

    # Keep process doubles local: platform.platform() also uses stdlib subprocess.
    monkeypatch.setattr(qualification, "subprocess", SimpleNamespace(**vars(subprocess)))
    project = tmp_path / "project"
    tests = project / "tests"
    tests.mkdir(parents=True)
    (tests / "test_candidate.py").write_text("def test_candidate(): pass\n")
    adapters = project / "scripts/benchmarks/terminal_bench"
    adapters.mkdir(parents=True)
    (adapters / "__init__.py").write_text("")
    monkeypatch.setattr(qualification, "ROOT", project)
    monkeypatch.setattr(qualification, "RELIABILITY_TESTS", ("test_candidate.py",))
    monkeypatch.setattr(qualification, "SAFETY_TESTS", ("test_candidate.py::test_candidate",))
    monkeypatch.setattr(qualification, "INSTALLED_TESTS", ("test_candidate.py",))
    monkeypatch.setattr(qualification, "_git", lambda *_: "0")
    monkeypatch.setattr(qualification.shutil, "which", lambda _: "controlled-uv")
    monkeypatch.setattr(qualification.platform, "platform", lambda: "controlled-platform")
    monkeypatch.setattr(
        qualification,
        "_source_identity",
        lambda: {"commit": "a" * 40, "dirty": False, "source_sha256": "b" * 64},
    )
    return qualification


def test_source_suite_budget_is_scoped_and_dispatched_with_unchanged_stage_limits(
    tmp_path, monkeypatch
):
    qualification = _controlled_qualification(tmp_path, monkeypatch)
    output = tmp_path / "qualification"
    calls = []

    class Process:
        def __init__(self, command, **_kwargs):
            self.command = command
            if command[1:4] == ["-m", "hatchling", "build"]:
                dist = output / "dist"
                dist.mkdir()
                (dist / "controlled.whl").write_bytes(b"controlled process boundary")

        def wait(self, timeout):
            active = json.loads((output / "manifest.json").read_text())["active_stage"]
            assert active["timeout_seconds"] == timeout
            calls.append((active["name"], timeout, self.command))
            return 0

    monkeypatch.setattr(qualification.subprocess, "Popen", Process)
    arguments = ["--require-clean", "--full", "--output-dir", str(output)]
    if os.name == "nt":
        arguments.append("--windows-managed-install")
    assert qualification.main(arguments) == 0
    expected = [
        ("source-reliability", 1800),
        ("source-safety", 900),
        ("source-full", 3600),
        ("build-wheel", 900),
        ("install-wheel", 900),
    ]
    if os.name == "nt":
        expected.append(("compile-installed-bytecode", 300))
    expected.append(("installed-faults", 180))
    assert [(name, timeout) for name, timeout, _ in calls] == expected
    for index, selectors in enumerate(
        (qualification.RELIABILITY_TESTS, qualification.SAFETY_TESTS)
    ):
        command = calls[index][2]
        assert command[1:8] == ["-m", "pytest", "-q", "-x", "--tb=short", "-p", "no:cacheprovider"]
        assert command[-len(selectors) :] == [
            str(qualification.ROOT / "tests" / name) for name in selectors
        ]
    manifest = json.loads((output / "manifest.json").read_text())
    assert manifest["status"] == "passed"
    assert "active_stage" not in manifest
    assert [(row["name"], row["timeout_seconds"]) for row in manifest["stages"]] == expected


def test_source_timeout_settles_owned_process_and_blocks_all_later_stages(tmp_path, monkeypatch):
    qualification = _controlled_qualification(tmp_path, monkeypatch)
    output = tmp_path / "qualification"
    processes = []
    cleaned = []

    class Process:
        def __init__(self, command, **_kwargs):
            self.command = command
            self.waits = []
            processes.append(self)

        def wait(self, timeout):
            self.waits.append(timeout)
            if len(self.waits) == 1:
                raise subprocess.TimeoutExpired(self.command, timeout)
            assert cleaned == [self]
            return 15

    monkeypatch.setattr(qualification.subprocess, "Popen", Process)
    monkeypatch.setattr(qualification, "_stop_owned_tree", cleaned.append)
    assert qualification.main(["--require-clean", "--output-dir", str(output)]) == 1
    assert len(processes) == 1
    assert processes[0].waits == [1800, 10]
    assert cleaned == processes
    manifest = json.loads((output / "manifest.json").read_text())
    assert manifest["status"] == "failed"
    assert len(manifest["stages"]) == 1
    stage = manifest["stages"][0]
    assert stage["name"] == "source-reliability"
    assert stage["timed_out"] is True
    assert stage["timeout_seconds"] == 1800
    assert stage["returncode"] == 15
    assert not (output / "dist").exists()


def test_source_failure_reports_before_later_cases_and_blocks_qualification(
    tmp_path, monkeypatch, capsys
):
    from scripts.qa import qualify_production_reliability as qualification

    project = tmp_path / "project"
    tests = project / "tests"
    tests.mkdir(parents=True)
    marker = project / "later-case-ran"
    (tests / "test_candidate.py").write_text(
        "from pathlib import Path\n"
        "import os\n"
        "def test_first_failure():\n"
        "    print('::error::from the test', os.environ['QUALIFICATION_API_KEY'], '\\u03b1')\n"
        "    assert False, 'synthetic qualification failure'\n"
        "def test_later_case():\n"
        f"    Path({str(marker)!r}).touch()\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(qualification, "ROOT", project)
    monkeypatch.setattr(qualification, "RELIABILITY_TESTS", ("test_candidate.py",))
    monkeypatch.setattr(
        qualification, "_source_identity", lambda: {"commit": "a" * 40, "dirty": False}
    )
    secret = "synthetic-value-4f9a1c7e"
    monkeypatch.setenv("QUALIFICATION_API_KEY", secret)
    monkeypatch.setenv("PYTHONIOENCODING", "utf-8")
    output = tmp_path / "qualification"

    assert qualification.main(["--require-clean", "--output-dir", str(output)]) == 1

    # The job's own output names the test and the reason, without the evidence download.
    shown = capsys.readouterr().out
    assert "FAILED " in shown and "::test_first_failure" in shown
    assert "synthetic qualification failure" in shown
    assert "source-reliability failed (exit code 1)" in shown
    assert secret not in shown
    assert not any(line.lstrip().startswith("::") for line in shown.splitlines())
    manifest = json.loads((output / "manifest.json").read_text())
    assert manifest["status"] == "failed"
    assert len(manifest["stages"]) == 1
    stage = manifest["stages"][0]
    assert stage["name"] == "source-reliability"
    assert stage["returncode"] == 1
    assert stage["timed_out"] is False
    assert "synthetic qualification failure" in (output / stage["log"]).read_text()
    assert not marker.exists()
    cases = list(ET.parse(output / "source-reliability.xml").iter("testcase"))
    assert len(cases) == 1
    assert cases[0].find("failure") is not None
    assert not (output / "dist").exists()


def test_failure_output_is_bounded_and_fits_a_narrow_console(tmp_path, monkeypatch):
    from scripts.qa import qualify_production_reliability as qualification

    log = tmp_path / "source-reliability.log"
    log.write_text("x" * 100_000 + "\n" + "line\n" * 1000 + "FAILED tests/\u03b1.py\n", "utf-8")
    console = io.TextIOWrapper(io.BytesIO(), encoding="cp1252")
    monkeypatch.setattr(qualification.sys, "stdout", console)

    qualification._show_failure("source-reliability", log)

    lines = console.buffer.getvalue().decode("cp1252").splitlines()
    assert lines[-1] == "| FAILED tests/?.py"
    assert len(lines) == 1 + qualification.FAILURE_TAIL_LINES


def test_qualification_inventory_references_existing_test_files():
    from scripts.qa.qualify_production_reliability import (
        INSTALLED_TESTS,
        RELIABILITY_TESTS,
        SAFETY_TESTS,
    )

    for entry in (*RELIABILITY_TESTS, *SAFETY_TESTS, *INSTALLED_TESTS):
        assert (ROOT / "tests" / entry.split("::", 1)[0]).is_file(), entry
    assert "test_objective_removed.py" in RELIABILITY_TESTS
    assert "test_task_evidence_lifecycle.py" in RELIABILITY_TESTS


def test_tag_publication_requires_successful_exact_source_platform_qualification():
    """A green package smoke job in another workflow cannot authorize publication."""
    for name in ("ci.yml", "release.yml"):
        policy = yaml.safe_load((ROOT / ".github/workflows" / name).read_text())
        bounded_gate = policy["jobs"]["reliability-qualification"]
        assert bounded_gate["timeout-minutes"] == 40
        commands = [step.get("run", "") for step in bounded_gate["steps"]]
        assert any(
            "scripts/qa/qualify_production_reliability.py" in command
            and "--require-clean" in command
            for command in commands
        )
    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    jobs = workflow["jobs"]
    gate = jobs["reliability-qualification"]
    assert gate["needs"] == "validate-release-source"
    assert set(gate["strategy"]["matrix"]["os"]) == {
        "ubuntu-latest",
        "windows-latest",
        "macos-15",
    }
    assert not gate.get("continue-on-error", False)
    checkout = next(step for step in gate["steps"] if "actions/checkout@" in step.get("uses", ""))
    assert checkout["with"]["ref"] == "${{ needs.validate-release-source.outputs.commit }}"
    qualification = next(
        step
        for step in gate["steps"]
        if "scripts/qa/qualify_production_reliability.py" in step.get("run", "")
    )
    assert "--require-clean" in qualification["run"]
    assert "--frozen --no-sync" in qualification["run"]
    assert not qualification.get("continue-on-error", False)
    assert "if" not in qualification
    assert "if" not in gate

    def dependencies(job_id):
        needs = jobs[job_id].get("needs", [])
        return [needs] if isinstance(needs, str) else needs

    def ancestors(job_id):
        direct = dependencies(job_id)
        return set(direct).union(*(ancestors(item) for item in direct))

    for publisher in ("publish-pypi", "github-release"):
        assert "reliability-qualification" in ancestors(publisher)
        # No status override may let a failed/skipped required job publish.
        for job_id in {publisher, *ancestors(publisher)}:
            assert "if" not in jobs[job_id]
            assert not jobs[job_id].get("continue-on-error", False)


def test_release_reuses_complete_ci_with_native_prerequisites():
    from scripts.release.validate_completed_ci import REQUIRED_JOBS

    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["test"]
    release_jobs = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())["jobs"]
    ci_setup = next(step for step in ci["steps"] if "bwrap --unshare-all" in step.get("run", ""))
    ci_test = next(step for step in ci["steps"] if step.get("name") == "Test")
    assert ci["steps"].index(ci_setup) < ci["steps"].index(ci_test)
    assert ci_test["env"]["ALYSIS_RUN_BWRAP_RUNTIME_TESTS"] == "1"
    assert ci_test["env"]["ALYSIS_TEST_OFFICE_SOFFICE"] == "/usr/bin/soffice"
    for step in (ci_setup, ci_test):
        assert "if" not in step
        assert not step.get("continue-on-error", False)
    # The release requires exactly the test jobs CI runs: every Python version, every shard.
    matrix = ci["strategy"]["matrix"]
    ci_test_jobs = {
        ci["name"]
        .replace("${{ matrix.python-version }}", version)
        .replace("${{ matrix.shard }}", str(shard))
        for version in matrix["python-version"]
        for shard in matrix["shard"]
    }
    assert ci_test_jobs == {name for name in REQUIRED_JOBS if name.startswith("test (")}
    verification = next(
        step
        for step in release_jobs["validate-release-source"]["steps"]
        if "scripts/release/validate_completed_ci.py" in step.get("run", "")
    )
    assert "if" not in verification
    assert not verification.get("continue-on-error", False)
    assert "validate-release-source" in release_jobs["build"]["needs"]
    assert not any(step.get("name") == "Test" for step in release_jobs["build"]["steps"])


def test_ci_full_suite_runs_on_four_processes_with_one_file_per_worker():
    ci = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]["test"]
    ci_test = next(step for step in ci["steps"] if step.get("name") == "Test")
    command = shlex.split(ci_test["run"])
    assert command[:5] == ["uv", "run", "--frozen", "--no-sync", "pytest"]
    arguments = command[5:]
    # Parallel, but each file stays on one worker so module fixtures share a process.
    assert arguments[arguments.index("-n") + 1] == "4"
    assert arguments[arguments.index("--dist") + 1] == "loadfile"
    # A crashed worker fails the run; it is never restarted to hide the crash.
    assert "--max-worker-restart=0" in arguments
    # Slow-test reporting and the uploaded results are kept.
    assert "--durations=50" in arguments
    assert any(argument.startswith("--junitxml=") for argument in arguments)
    assert not any(argument.startswith(("-p", "--deselect", "-k")) for argument in arguments)
    # The suite is split by test file into shards 1 to N, one job each, so together they run it all.
    from scripts.release.validate_completed_ci import TEST_SHARDS

    assert ci_test["run"].count("--test-shard") == 1
    assert f"--test-shard=${{{{ matrix.shard }}}}/{TEST_SHARDS}" in ci_test["run"]
    assert ci["strategy"]["matrix"]["shard"] == list(range(1, TEST_SHARDS + 1))
    assert ci["name"].endswith(f"shard ${{{{ matrix.shard }}}} of {TEST_SHARDS})")
    assert not ci["strategy"].get("fail-fast", True)
    # The job installs the dev extra, which must carry the worker plugin.
    sync = next(step for step in ci["steps"] if "uv sync" in step.get("run", ""))
    assert "--extra dev" in sync["run"]
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    dev = pyproject["project"]["optional-dependencies"]["dev"]
    assert any(requirement.startswith("pytest-xdist") for requirement in dev)
