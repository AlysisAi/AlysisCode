from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from alysis_code.agent.regression_baseline import parse_test_report
from alysis_code.agent.verification import (
    TurnExecutionState,
    _completion_gate_problems,
    _record_tool_effect,
    scope_environment_is_host,
)
from alysis_code.config import AppConfig
from alysis_code.run_outcome import outcome_note_payload
from alysis_code.sandbox_runner import DisabledShellRunner, HostShellRunner
from alysis_code.tools.shell import shell_run
from alysis_code.verify_gate import run_task_verification, verify_run_result_to_payload

_PYTHON = (
    subprocess.list2cmdline([Path(sys.executable).as_posix()])
    if os.name == "nt"
    else shlex.quote(sys.executable)
)
_CONTRACT = f"{_PYTHON} -m unittest discover"
_CHECK = f"{_PYTHON} check_api.py"


def _fixture(root: Path, *, correct: bool = False) -> None:
    root.mkdir(exist_ok=True)
    (root / "api.py").write_text(
        "def combine(a, b):\n    return sum((a, b))\n"
        if correct
        else "def combine(a, b):\n    return a - b\n"
    )
    (root / "check_api.py").write_text(
        "import sys\nfrom api import combine\n"
        "if sys.argv[1:] != ['skip']:\n    assert combine(2, 3) == 5, 'sum failed'\n"
    )
    (root / "other_check.py").write_text(
        "from api import combine\nassert combine(4, 7) == 11, 'other sum failed'\n"
    )
    (root / "tests").mkdir(exist_ok=True)
    (root / "tests/__init__.py").write_text("")
    (root / "tests/test_existing.py").write_text(
        "import unittest\nclass Existing(unittest.TestCase):\n"
        "    def test_existing(self):\n        self.assertEqual(1 + 1, 2)\n"
    )


def _state() -> TurnExecutionState:
    return TurnExecutionState(
        execution_requested=True,
        expected_verification_commands={_CONTRACT},
        touched_repo_paths={"api.py", "check_api.py", "other_check.py"},
    )


def _observe(root, state, tool, command=_CHECK, *, environment_known=True, known_commands=None):
    before = {path.name: path.read_bytes() for path in root.glob("*.py")}
    if tool == "shell_run":
        arguments = {"cmd": command, "cwd": "."}
        result = shell_run(root=root, cmd=command, runner=HostShellRunner(), timeout_s=20)
    else:
        commands = [command] if isinstance(command, str) else command
        arguments = {"commands": commands}
        executed = run_task_verification(
            root=root,
            commands=commands,
            artifact_path=root / "verification-output.txt",
            cfg=AppConfig(model="unused", extra_fields={"verify_sandbox": {"mode": "off"}}),
            timeout_s=20,
        )
        result = verify_run_result_to_payload(root=root, result=executed)
        # As the tool does: the preview in the payload is too short to name the tests.
        for item, row in zip(executed.command_results, result["command_results"], strict=True):
            row["host_test_report"] = parse_test_report(item.output).as_payload()
    changed = [
        path.name for path in root.glob("*.py") if before.get(path.name) != path.read_bytes()
    ]
    if not environment_known:
        # Simulate an opaque runner that cannot supply execution context.
        result.pop("verification_execution_scope", None)
        for item in result.get("command_results", []):
            item.pop("verification_execution_scope", None)
    if changed:
        result["touched_repo_paths"] = changed
    _record_tool_effect(
        root=root,
        state=state,
        tool_name=tool,
        arguments=arguments,
        status="ok",
        result=result,
        known_verification_commands=[_CONTRACT] if known_commands is None else known_commands,
        scope_environment_known=environment_known,
    )
    return result


def _problems(state, **options):
    return _completion_gate_problems(
        state=state,
        final_text="Implemented and checked the API.",
        blocked=False,
        verification_expected=True,
        require_material_edit_evidence=False,
        evidence_v2=True,
        turn_intent="execute",
        **options,
    )


@pytest.fixture(autouse=True)
def _stable_native_environment(monkeypatch):
    monkeypatch.setenv("ALYSIS_VERIFY_SANDBOX_MODE", "off")
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_same_executed_supplemental_check_resolves_failure_without_covering_contract(
    tmp_path, tool
):
    _fixture(tmp_path)
    original_checker = (tmp_path / "check_api.py").read_bytes()
    state = _state()
    _observe(tmp_path, state, tool)
    assert state.last_verification_passed is False
    assert "sum failed" in state.last_verification_failure_snippet
    _fixture(tmp_path, correct=True)
    state.note_verification_relevant_edit()
    result = _observe(tmp_path, state, tool)
    assert (tmp_path / "check_api.py").read_bytes() == original_checker
    assert result["verification_evidence_supplemental_only"] is True
    assert result["verification_evidence_allowed"] is False
    assert state.last_verification_passed is True
    assert state.last_verification_failure_snippet == ""
    assert not state.observed_verification_failures
    assert not state.covered_verification_commands
    assert state.missing_verification_commands() == {_CONTRACT}
    assert _problems(state) == ["verification_incomplete"]


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_resolving_one_failure_preserves_the_other_and_its_diagnostic(tmp_path, tool):
    _fixture(tmp_path)
    state = _state()
    _observe(tmp_path, state, tool)
    other = _CHECK.replace("check_api.py", "other_check.py")
    _observe(tmp_path, state, tool, other)
    assert len(state.observed_verification_failures) == 2
    _fixture(tmp_path, correct=True)
    state.note_verification_relevant_edit()
    _observe(tmp_path, state, tool)
    assert state.last_verification_passed is False
    assert len(state.observed_verification_failures) == 1
    assert "other sum failed" in state.last_verification_failure_snippet
    assert "verification_failed" in _problems(state)
    _observe(tmp_path, state, tool, other)
    assert not state.observed_verification_failures
    assert _problems(state) == ["verification_incomplete"]


def _script(code: str) -> str:
    return f'{_PYTHON} -c "{code}"'


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_a_script_written_anew_after_the_change_stands_for_the_old_one(tmp_path, tool):
    """The change gives the function a parameter, so what failed before can't run again as it was."""
    _fixture(tmp_path, correct=True)
    state = _state()
    _observe(
        tmp_path,
        state,
        tool,
        _script("from api import combine; assert combine(2, 3) == 6, 'λάθος'"),
    )
    assert len(state.observed_verification_failures) == 1
    (tmp_path / "api.py").write_text("def combine(a, b, plus=0):\n    return a + b + plus\n")
    state.note_verification_relevant_edit()
    after = _script("from api import combine; assert combine(2, 3, plus=1) == 6")
    _observe(tmp_path, state, tool, after)
    assert not state.observed_verification_failures
    assert _problems(state) == ["verification_incomplete"]


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
@pytest.mark.parametrize("difference", ["other function", "no change", "own file", "still fails"])
def test_another_script_does_not_stand_for_a_failed_one(tmp_path, tool, difference):
    _fixture(tmp_path)
    (tmp_path / "other.py").write_text("def other(a, b):\n    return a + b\n")
    state = _state()
    failed = _script("from api import combine; assert combine(2, 3) == 5")
    _observe(tmp_path, state, tool, _CHECK if difference == "own file" else failed)
    assert len(state.observed_verification_failures) == 1
    if difference != "no change":
        state.note_verification_relevant_edit()
    after = {
        "other function": _script("from other import other; assert other(2, 3) == 5"),
        "still fails": _script("from api import combine; assert combine(4, 3) == 7"),
    }.get(difference, _script("from api import combine; assert combine(3, 2) == 1"))
    _observe(tmp_path, state, tool, after)
    assert state.observed_verification_failures
    assert "verification_failed" in _problems(state)


def _typed_in(code: str) -> str:
    return f"{_PYTHON} - <<'PY'\n{code}\nPY"


_SUMS = """import csv, json
from pathlib import Path
shops = {'%s': 0}
for line in [['Βόλος', 3], ['Βόλος', 4]]:
    shops[line[0]] += line[1]
assert sum(shops.values()) == 7
Path('σύνολα.py').write_text(json.dumps(shops), encoding='utf-8')
print(sorted(shops))
"""


@pytest.mark.skipif(os.name == "nt", reason="cmd.exe has no here-documents")
def test_the_same_check_in_a_here_document_resolves_its_failure(tmp_path):
    _fixture(tmp_path)
    state = _state()
    check = _typed_in("from api import combine\nassert combine(2, 3) == 5, 'λάθος'")
    _observe(tmp_path, state, "shell_run", check)
    assert "λάθος" in state.last_verification_failure_snippet
    _fixture(tmp_path, correct=True)
    state.note_verification_relevant_edit()
    _observe(tmp_path, state, "shell_run", check.replace("2, 3", "5, 0"))
    assert not state.observed_verification_failures
    _fixture(tmp_path)
    _observe(tmp_path, state, "shell_run", check)
    _fixture(tmp_path, correct=True)
    _observe(tmp_path, state, "shell_run", check)
    assert not state.observed_verification_failures


@pytest.mark.skipif(os.name == "nt", reason="cmd.exe has no here-documents")
def test_a_script_that_broke_by_its_own_mistake_and_was_corrected_is_no_failed_check(tmp_path):
    _fixture(tmp_path, correct=True)
    state = _state()
    _observe(tmp_path, state, "shell_run", _typed_in(_SUMS % "volos"))
    assert len(state.observed_verification_failures) == 1
    _observe(tmp_path, state, "shell_run", _typed_in(_SUMS % "Βόλος"))
    assert not state.observed_verification_failures


@pytest.mark.skipif(shutil.which("node") is None or os.name == "nt", reason="needs Node")
def test_a_corrected_node_script_is_no_failed_check(tmp_path):
    _fixture(tmp_path, correct=True)
    state = _state()
    code = "const t = {'総額': [1, 2]}; console.log(t['%s'].length); const assert = require('assert'); assert.ok(t);"
    _observe(tmp_path, state, "shell_run", f'node -e "{code % "合計"}"')
    assert len(state.observed_verification_failures) == 1
    _observe(tmp_path, state, "shell_run", f'node -e "{code % "総額"}"')
    assert not state.observed_verification_failures


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
@pytest.mark.parametrize("difference", ["error in the work", "assertion", "leaves it out"])
def test_a_script_that_found_a_fault_stays_open_without_a_change(tmp_path, tool, difference):
    _fixture(tmp_path, correct=True)
    failed = {
        "error in the work": "from api import combine; assert combine('a', 1) == 2",
        "assertion": "from api import combine; assert combine(1, 1) == 3",
        "leaves it out": "from api import combine; assert combine(1) == 1",
    }[difference]
    state = _state()
    _observe(tmp_path, state, tool, _script(failed))
    after = (
        "import api; assert api"
        if difference == "leaves it out"
        else "from api import combine; assert combine(1, 1) == 2"
    )
    _observe(tmp_path, state, tool, _script(after))
    assert len(state.observed_verification_failures) == 1


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_a_script_that_writes_files_does_not_stand_for_a_failed_assertion(tmp_path, tool):
    _fixture(tmp_path)
    state = _state()
    _observe(tmp_path, state, tool, _script("from api import combine; assert combine(2, 3) == 5"))
    state.note_verification_relevant_edit()
    text = "'def combine(a, b): return 5'"
    after = f"import api; open('api.py', 'w').write({text}); from api import combine; "
    _observe(tmp_path, state, tool, _script(after + "assert combine(3, 2) == 1; print('größer')"))
    assert "combine(a, b): return 5" in (tmp_path / "api.py").read_text()
    assert len(state.observed_verification_failures) == 1


def _tests_in_a_folder(root: Path, *, right: bool = True) -> None:
    (root / "programa").mkdir()
    (root / "programa/soma.py").write_text(
        "def soma(a, b):\n    return a + b\n" if right else "def soma(a, b):\n    return a - b\n"
    )
    (root / "provas").mkdir()
    (root / "provas/test_soma.py").write_text(
        "from programa.soma import soma\n\n\ndef test_adição():\n    assert soma(2, 3) == 5\n",
        encoding="utf-8",
    )
    (root / "provas/test_outra.py").write_text("def test_outra():\n    assert True\n")


# Started like this, pytest doesn't look for modules in the current folder: the test file can't load.
_BARE = "pytest -q provas/test_soma.py"
_AS_MODULE = f"{_PYTHON} -m pytest provas/test_soma.py"


def _pytest_on_path(monkeypatch) -> None:
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]])
    )
    monkeypatch.delenv("PYTHONPATH", raising=False)


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_tests_that_ran_after_a_start_that_loaded_nothing_leave_no_failure(
    tmp_path, monkeypatch, tool
):
    _pytest_on_path(monkeypatch)
    _tests_in_a_folder(tmp_path)
    state = _state()
    _observe(tmp_path, state, tool, _BARE)
    assert len(state.observed_verification_failures) == 1
    _observe(tmp_path, state, tool, _AS_MODULE)
    assert not state.observed_verification_failures


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
@pytest.mark.parametrize("difference", ["other tests", "still fails", "a test had failed"])
def test_a_start_that_loaded_nothing_stays_open_until_its_own_tests_pass(
    tmp_path, monkeypatch, tool, difference
):
    _pytest_on_path(monkeypatch)
    _tests_in_a_folder(tmp_path, right=difference == "other tests")
    state = _state()
    first = f"{_AS_MODULE} --tb=short" if difference == "a test had failed" else _BARE
    _observe(tmp_path, state, tool, first)
    assert state.observed_verification_failures
    if difference == "a test had failed":
        (tmp_path / "programa/soma.py").write_text("def soma(a, b):\n    return a + b\n")
        state.note_verification_relevant_edit()
    after = _AS_MODULE.replace("soma", "outra") if difference == "other tests" else _AS_MODULE
    _observe(tmp_path, state, tool, after)
    assert state.observed_verification_failures


@pytest.mark.skipif(os.name == "nt", reason="cmd.exe has its own exit code for a missing program")
@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_a_missing_test_program_is_no_failed_check(tmp_path, tool):
    _fixture(tmp_path)
    state = TurnExecutionState(execution_requested=True, touched_repo_paths={"api.py"})
    missing = "vendor/bin/phpunit prüfung"
    _observe(tmp_path, state, tool, missing)
    payload = state.as_payload()
    assert payload["unresolved_observed_verification_failures"] == 1
    assert payload["observed_programs_missing"] == 1

    record = {
        "problems": ["verification_failed"],
        "verification_failures": {
            "required_count": 0,
            "observed_count": 1,
            "program_missing_count": 1,
        },
    }
    notes = [note["note"] for note in outcome_note_payload({**record, "material_paths": ["a.php"]})]
    assert notes == ["change_untested"]
    # Another check passed, or nothing was changed: there is nothing to warn about.
    assert not outcome_note_payload(
        {**record, "material_paths": ["a.php"], "observed_passing_checks": 1}
    )
    assert not outcome_note_payload(record)
    # A check that ran and failed still is one.
    failed = {**record["verification_failures"], "observed_count": 2}
    assert outcome_note_payload({**record, "verification_failures": failed}) == [
        {"note": "observed_checks_failed", "count": 1}
    ]


@pytest.mark.parametrize("suite_first", [True, False])
def test_a_repaired_check_counts_beside_a_test_that_failed_before(tmp_path, suite_first):
    """The reported case and the whole suite in one step; the suite has an older failing test."""
    _fixture(tmp_path)
    (tmp_path / "tests/test_existing.py").write_text(
        "import unittest\nclass Παλιό(unittest.TestCase):\n"
        "    def test_παλιό(self):\n        self.assertEqual(1 + 1, 3)\n",
        encoding="utf-8",
    )
    state = TurnExecutionState(execution_requested=True, touched_repo_paths={"api.py"})
    batch = [_CONTRACT, _CHECK] if suite_first else [_CHECK, _CONTRACT]
    _observe(tmp_path, state, "verify_run", batch, known_commands=[])
    assert len(state.observed_verification_failures) == 2

    (tmp_path / "api.py").write_text("def combine(a, b):\n    return sum((a, b))\n")
    state.note_material_edit()
    state.note_verification_relevant_edit()
    _observe(tmp_path, state, "verify_run", batch, known_commands=[])
    [left] = state.observed_verification_failures.values()
    assert left.command == _CONTRACT
    assert "verification_failed" not in _problems(state, regression_baseline_enabled=True)
    assert len(state.latest_completion_certificate["pre_existing_failures"]) == 1
    [older] = state.note_failures_from_before()
    assert "test_παλιό" in older

    # Broken again beside the same older failure: that is a failed check.
    (tmp_path / "api.py").write_text("def combine(a, b):\n    return a - b\n")
    state.note_verification_relevant_edit()
    _observe(tmp_path, state, "verify_run", batch, known_commands=[])
    assert "verification_failed" in _problems(state, regression_baseline_enabled=True)
    state.note_failures_from_before()
    assert state.observed_failures_from_before == 1
    assert len(state.observed_verification_failures) == 2


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
@pytest.mark.parametrize(
    "difference",
    ["arguments", "cwd", "cd_symlink", "environment", "unknown_failure", "unknown_pass"],
)
def test_passing_different_or_unknown_context_does_not_resolve_failure(
    tmp_path, monkeypatch, request, tool, difference
):
    _fixture(tmp_path)
    state = _state()
    command = _CHECK
    if difference == "cd_symlink":
        request.getfixturevalue("require_symlinks")
        _fixture(tmp_path / "first")
        _fixture(tmp_path / "second", correct=True)
        (tmp_path / "working").symlink_to(tmp_path / "first", target_is_directory=True)
        command = "cd working && " + _CHECK
    _observe(tmp_path, state, tool, command, environment_known=difference != "unknown_failure")
    before = dict(state.observed_verification_failures)
    root = tmp_path
    if difference == "cwd":
        root = tmp_path / "other"
        _fixture(root, correct=True)
    elif difference == "arguments":
        command += " skip"
    elif difference == "cd_symlink":
        (tmp_path / "working").unlink()
        (tmp_path / "working").symlink_to(tmp_path / "second", target_is_directory=True)
    else:
        _fixture(root, correct=True)
        if difference == "environment":
            monkeypatch.setenv("OUTCOME_CHECK_CONTEXT", "different")
    _observe(root, state, tool, command, environment_known=difference != "unknown_pass")
    assert state.last_verification_passed is False
    assert state.observed_verification_failures == before
    assert "verification_failed" in _problems(state)


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_passing_required_suite_does_not_hide_unresolved_supplemental_failure(tmp_path, tool):
    _fixture(tmp_path)
    state = _state()
    _observe(tmp_path, state, tool)
    _observe(tmp_path, state, tool, _CONTRACT)
    assert state.covered_verification_commands == {_CONTRACT}
    assert state.last_verification_passed is False
    assert "sum failed" in state.last_verification_failure_snippet
    assert "verification_failed" in _problems(state)


@pytest.mark.parametrize("mode, expected", [("strict", False), ("off", True), ("invalid", False)])
@pytest.mark.parametrize("runner", [HostShellRunner(), DisabledShellRunner()])
def test_verifier_environment_uses_its_own_runner_selection(monkeypatch, mode, expected, runner):
    monkeypatch.delenv("ALYSIS_VERIFY_SANDBOX_MODE", raising=False)
    cfg = AppConfig(model="unused", extra_fields={"verify_sandbox": {"mode": mode}})
    assert scope_environment_is_host(runner, verification_config=cfg) is expected
    assert scope_environment_is_host(runner) is isinstance(runner, HostShellRunner)


@pytest.mark.parametrize("kind", ["skipped", "not_run", "missing_output"])
def test_unobserved_result_neither_resolves_failure_nor_adds_permanent_failure(tmp_path, kind):
    _fixture(tmp_path)
    state = _state()
    _observe(tmp_path, state, "verify_run")
    failed = dict(state.observed_verification_failures)
    item = {
        "command": _CHECK,
        "effective_command": _CHECK,
        "exit_code": 0 if kind == "missing_output" else None,
        "real_execution": kind == "missing_output",
        "ok": kind == "missing_output",
        "status": "passed" if kind == "missing_output" else kind,
    }
    result = {
        "commands": [_CHECK],
        "command_results": [item],
        "all_passed": kind == "missing_output",
    }
    _record_tool_effect(
        root=tmp_path,
        state=state,
        tool_name="verify_run",
        arguments={"commands": [_CHECK]},
        status="ok",
        result=result,
        known_verification_commands=[_CONTRACT],
    )
    assert state.observed_verification_failures == failed
    _fixture(tmp_path, correct=True)
    _observe(tmp_path, state, "verify_run")
    assert state.last_verification_passed is True
    assert not state.observed_verification_failures


def test_required_command_reconciliation_remains_available_with_default_strict_scope(
    tmp_path, monkeypatch
):
    _fixture(tmp_path)
    test_file = tmp_path / "tests/test_existing.py"
    passing = test_file.read_text()
    test_file.write_text(passing.replace("1 + 1, 2", "1 + 1, 3"))
    state = _state()
    monkeypatch.delenv("ALYSIS_VERIFY_SANDBOX_MODE", raising=False)
    default_config = AppConfig(model="unused")
    environment_known = scope_environment_is_host(
        HostShellRunner(), verification_config=default_config
    )
    assert environment_known is False
    # Obtain real process outcomes through the host helper, then explicitly mark
    # scope unknown as the default strict verifier does. No sandbox is faked.
    _observe(tmp_path, state, "verify_run", _CONTRACT, environment_known=environment_known)
    assert state.last_verification_passed is False
    assert state.failed_verification_commands() == {_CONTRACT}
    assert not state.observed_verification_failures
    test_file.write_text(passing)
    _observe(tmp_path, state, "verify_run", _CONTRACT, environment_known=environment_known)
    assert state.last_verification_passed is True
    assert state.failed_verification_commands() == set()
    assert _problems(state) == []


def test_test_failure_attribution_cannot_hide_an_outstanding_non_test_failure(tmp_path):
    _fixture(tmp_path)
    test_file = tmp_path / "tests/test_existing.py"
    test_file.write_text(test_file.read_text().replace("1 + 1, 2", "1 + 1, 3"))
    state = _state()
    narrow = _CONTRACT + " -s tests -v"
    _observe(tmp_path, state, "shell_run", narrow)
    _observe(tmp_path, state, "shell_run")
    state.note_verification_relevant_edit()
    _observe(tmp_path, state, "shell_run", narrow)
    assert state.last_verification_attempt_was_test_run is True
    assert len(state.observed_verification_failures) == 2
    assert state.compute_regression_diff(enabled=True).pre_existing
    problems = _completion_gate_problems(
        state=state,
        final_text="The suite failure predates this edit.",
        blocked=False,
        verification_expected=True,
        require_material_edit_evidence=False,
        evidence_v2=True,
        turn_intent="execute",
        regression_baseline_enabled=True,
    )
    assert "verification_failed" in problems


@pytest.mark.parametrize("older_failure", [False, True])
def test_attributed_test_failure_cannot_hide_an_older_unattributed_observation(
    tmp_path, older_failure
):
    _fixture(tmp_path)
    for name in ["test_existing.py", "test_other.py"]:
        (tmp_path / "tests" / name).write_text(
            "import unittest\nclass Existing(unittest.TestCase):\n"
            "    def test_existing(self):\n        self.assertEqual(1 + 1, 3)\n"
        )
    state = _state()
    prefix = f"{_PYTHON} -m unittest "
    if older_failure:
        _observe(tmp_path, state, "shell_run", prefix + "tests.test_existing -v")
    current = prefix + "tests.test_other -v"
    _observe(tmp_path, state, "shell_run", current)
    state.note_verification_relevant_edit()
    _observe(tmp_path, state, "shell_run", current)
    assert state.compute_regression_diff(enabled=True).pre_existing
    problems = _completion_gate_problems(
        state=state,
        final_text="The test failure predates this edit.",
        blocked=False,
        verification_expected=True,
        require_material_edit_evidence=False,
        evidence_v2=True,
        turn_intent="execute",
        regression_baseline_enabled=True,
    )
    assert ("verification_failed" in problems) is older_failure


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_zero_exit_that_changes_verified_source_does_not_retire_failure(tmp_path, tool):
    _fixture(tmp_path)
    state = _state()
    _observe(tmp_path, state, tool)
    failed = dict(state.observed_verification_failures)
    (tmp_path / "check_api.py").write_text(
        "from pathlib import Path\n"
        "Path('api.py').write_text('def combine(a, b): return a + b\\n')\n"
    )
    result = _observe(tmp_path, state, tool)
    assert result["touched_repo_paths"] == ["api.py"]
    assert state.last_verification_passed is False
    assert state.observed_verification_failures == failed


def test_unknown_targeted_failure_recovers_only_after_genuine_required_execution(
    tmp_path, monkeypatch
):
    _fixture(tmp_path)
    (tmp_path / "tests/test_api.py").write_text(
        "import unittest\nfrom api import combine\nclass Api(unittest.TestCase):\n"
        "    def test_sum(self):\n        self.assertEqual(combine(2, 3), 5)\n"
    )
    monkeypatch.delenv("ALYSIS_VERIFY_SANDBOX_MODE", raising=False)
    unknown_scope = scope_environment_is_host(
        HostShellRunner(), verification_config=AppConfig(model="unused")
    )
    assert unknown_scope is False
    targeted = f"{_PYTHON} -m unittest tests.test_api -v"
    state = _state()
    first = _observe(tmp_path, state, "verify_run", targeted, environment_known=unknown_scope)
    assert first["verification_evidence_supplemental_only"] is True
    assert state.last_verification_passed is False
    _fixture(tmp_path, correct=True)
    state.note_verification_relevant_edit()
    second = _observe(tmp_path, state, "verify_run", targeted, environment_known=unknown_scope)
    assert second["all_passed"] is True
    assert state.last_verification_passed is False
    assert state.observed_verification_failures
    assert state.missing_verification_commands() == {_CONTRACT}
    third = _observe(tmp_path, state, "verify_run", _CONTRACT, environment_known=unknown_scope)
    assert third["verification_evidence_allowed"] is True
    assert not state.observed_verification_failures
    assert state.last_verification_passed is True
    assert _problems(state) == []


@pytest.mark.parametrize(
    "incomplete", ["failed", "skipped", "empty", "partial", "missing_output", "failed_boundary"]
)
def test_incomplete_required_result_does_not_release_unknown_failure(tmp_path, incomplete):
    _fixture(tmp_path)
    state = _state()
    _observe(tmp_path, state, "verify_run", environment_known=False)
    previous = dict(state.observed_verification_failures)
    row = {
        "command": _CONTRACT,
        "effective_command": _CONTRACT,
        "exit_code": 0,
        "ok": True,
        "real_execution": True,
        "output_preview": "Ran 1 test in 0.001s\n\nOK\n",
    }
    result = {"commands": [_CONTRACT], "command_results": [row], "all_passed": True}
    if incomplete == "failed":
        row.update(
            exit_code=1, ok=False, output_preview="Ran 1 test in 0.001s\nFAILED (failures=1)\n"
        )
        result["all_passed"] = False
    elif incomplete == "skipped":
        row.update(
            exit_code=None,
            real_execution=False,
            status="skipped",
            non_execution_reason="no_tests_collected",
        )
    elif incomplete == "empty":
        result["command_results"] = []
    elif incomplete == "partial":
        result["commands"] = [_CONTRACT, _CHECK]
    elif incomplete == "missing_output":
        row.pop("output_preview")
    _record_tool_effect(
        root=tmp_path,
        state=state,
        tool_name="verify_run",
        arguments={"commands": result["commands"]},
        status="failed" if incomplete == "failed_boundary" else "ok",
        result=result,
        known_verification_commands=[_CONTRACT],
        scope_environment_known=False,
    )
    assert state.observed_verification_failures == previous
    assert state.last_verification_passed is False


@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_no_contract_unknown_context_keeps_legacy_accepted_pass_recovery(tmp_path, tool):
    _fixture(tmp_path)
    state = _state()
    state.expected_verification_commands.clear()
    _observe(tmp_path, state, tool, environment_known=False, known_commands=[])
    assert state.last_verification_passed is False
    assert state.observed_verification_failures
    _fixture(tmp_path, correct=True)
    result = _observe(tmp_path, state, tool, environment_known=False, known_commands=[])
    assert result["verification_evidence_allowed"] is True
    assert not state.observed_verification_failures
    assert state.last_verification_passed is True
    assert not state.covered_verification_commands
    assert _problems(state) == []


@pytest.mark.parametrize("command", ["diff", "cmp"])
@pytest.mark.parametrize("changed_first", [False, True])
def test_two_files_that_differ_before_any_change_are_no_failed_check(
    tmp_path, command, changed_first
):
    if shutil.which(command) is None:
        pytest.skip(f"no {command} on this computer")
    (tmp_path / "カレー.md").write_text("- 牛肉 400g\n", encoding="utf-8")
    (tmp_path / "カレー コピー.md").write_text("- 牛肉 500g\n", encoding="utf-8")
    state = TurnExecutionState(execution_requested=True)
    if changed_first:
        state.turn_touched_repo_paths.add("カレー.md")

    result = _observe(
        tmp_path, state, "shell_run", f'{command} "カレー.md" "カレー コピー.md"', known_commands=[]
    )

    assert result["exit_code"] == 1
    assert bool(state.observed_verification_failures) is changed_first
    assert (state.last_verification_passed is False) is changed_first


def test_a_comparison_that_did_not_work_stays_a_failed_check(tmp_path):
    if shutil.which("diff") is None:
        pytest.skip("no diff on this computer")
    (tmp_path / "erwartet.txt").write_text("eins\n", encoding="utf-8")
    state = TurnExecutionState(execution_requested=True)

    result = _observe(
        tmp_path, state, "shell_run", "diff erwartet.txt fehlt.txt", known_commands=[]
    )

    assert result["exit_code"] == 2
    assert state.observed_verification_failures
