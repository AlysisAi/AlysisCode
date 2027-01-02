"""Windows verifier paths retain their spelling and their actual exit status."""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest

from alysis_code.agent.verification_commands import _matching_effective_verification_commands
from alysis_code.config import split_verify_command_parts
from alysis_code.verification_command_analysis import analyze_verification_command
from alysis_code.verification_contract import build_verification_command_specs
from alysis_code.verify_gate import (
    _expand_verification_command_globs,
    assess_verification_command_execution,
)


@pytest.mark.parametrize(
    ("command", "argv", "family"),
    [
        (
            r".\.runtime\node.exe --test invoice.test.js",
            (r".\.runtime\node.exe", "--test", "invoice.test.js"),
            "node:test",
        ),
        (
            r'& "C:\Program Files\nodejs\node.exe" --test "tests\invoice test.js"',
            (r"C:\Program Files\nodejs\node.exe", "--test", r"tests\invoice test.js"),
            "node:test",
        ),
        (
            r"& '.\local runtime\node.exe' --test invoice.test.js",
            (r".\local runtime\node.exe", "--test", "invoice.test.js"),
            "node:test",
        ),
        (r"C:\tools\node.exe --test", (r"C:\tools\node.exe", "--test"), "node:test"),
        (r".\tools\npm.cmd test", (r".\tools\npm.cmd", "test"), "npm:test"),
    ],
)
def test_windows_verifier_is_a_single_assertive_command(command, argv, family):
    assert tuple(split_verify_command_parts(command)) == argv
    analysis = analyze_verification_command(command)
    assert analysis.is_valid_verifier
    assert analysis.parts == argv
    assert analysis.command_family == family
    assert analysis.shell_control_flow == "none"
    (spec,) = build_verification_command_specs([command], source="task_prompt")
    assert spec.validation_status == "VALID"
    assert spec.execution_mode == "ARGV"
    assert spec.argv == argv
    result = assess_verification_command_execution(
        command=command, exit_code=0, output="ℹ tests 7\nℹ pass 7\nℹ fail 0\n"
    )
    assert result.real_execution is True
    failure = assess_verification_command_execution(
        command=command, exit_code=1, output="ℹ tests 7\nℹ pass 6\nℹ fail 1\n"
    )
    assert failure.real_execution is not True


@pytest.mark.parametrize(
    "suffix",
    [
        "; exit 0",
        " || echo passed",
        " && echo passed",
        " & echo passed",
        " | Out-Null",
        "> result.txt",
        " $(exit 0)",
        " `; exit 0",
        "\nexit 0",
        ' --test-name-pattern "$FILTER"',
    ],
)
def test_windows_call_operator_does_not_admit_other_shell_expressions(suffix):
    command = r"& '.\.runtime\node.exe' --test" + suffix
    assert not analyze_verification_command(command).is_valid_verifier
    (spec,) = build_verification_command_specs([command], source="task_prompt")
    assert spec.validation_status == "INVALID"


@pytest.mark.parametrize(
    "command",
    [
        r"& '.\.runtime\node.exe' --help",
        r"& '.\.runtime\node.exe' --test --version",
        r"& $runner --test",
        r"& { node --test; exit 0 }",
    ],
)
def test_non_test_or_dynamic_commands_remain_invalid(command):
    assert not analyze_verification_command(command).is_valid_verifier


@pytest.mark.parametrize("output", ["# tests 0\n# pass 0\n", "ℹ tests 0\nℹ pass 0\n"])
def test_zero_node_tests_are_not_successful_verification(output):
    result = assess_verification_command_execution(
        command=r".\.runtime\node.exe --test", exit_code=0, output=output
    )
    assert result.real_execution is False
    assert result.non_execution_reason == "node_test_zero_tests"


def test_windows_quote_styles_cover_only_the_same_command():
    required = r".\.runtime\node.exe --test invoice.test.js"
    observed = r"& '.\.runtime\node.exe' --test 'invoice.test.js'"
    assert _matching_effective_verification_commands(
        observed_command=observed, effective_verification_commands=[required]
    ) == {required}
    for other in [
        r".\other\node.exe --test invoice.test.js",
        r".\.runtime\node.exe --test another.test.js",
    ]:
        assert not _matching_effective_verification_commands(
            observed_command=other, effective_verification_commands=[required]
        )


def test_windows_glob_expansion_keeps_executable_path_and_call_operator(tmp_path):
    (tmp_path / "one test.js").write_text("")
    command = r"& '.\local runtime\node.exe' --test *.js"
    expanded = _expand_verification_command_globs(command, root=tmp_path)
    assert expanded.startswith("& ")
    assert analyze_verification_command(expanded).parts == (
        r".\local runtime\node.exe",
        "--test",
        "one test.js",
    )


def test_native_execution_identity_binds_environment_policy_and_helper(tmp_path):
    from alysis_code.sandbox_settings import ShellSandboxSettings
    from alysis_code.windows_mxc import WindowsMxcRunner

    helper = tmp_path / "helper.exe"
    helper.write_bytes(b"first helper")
    runner = WindowsMxcRunner(ShellSandboxSettings(backend="windows-mxc"))
    policy = {
        "protocol": 4,
        "argv": ["shell", "npm.cmd test"],
        "cwd": str(tmp_path),
        "env": [["SYNTHETIC_SECRET", "never-publish-this-value"]],
        "read": [str(tmp_path)],
        "write": [str(tmp_path)],
        "deny_read": [],
        "deny_write": [],
        "network": "off",
        "local_preview": False,
        "enumerate": ["C:\\"],
        "discovery_deny": [],
        "parent_pid": 1,
        "parent_created": 1,
        "timeout_ms": 100,
    }

    def identity(request):
        return runner._execution_context(
            [str(helper), "mxc-run-request"], json.dumps(request).encode()
        )

    original = identity(policy)
    assert original.startswith("windows-mxc-v1:")
    assert "never-publish-this-value" not in original
    assert (
        identity(
            {
                **policy,
                "argv": ["shell", "different command"],
                "parent_pid": 2,
                "parent_created": 2,
                "timeout_ms": 200,
            }
        )
        == original
    )
    for key, value in {
        "env": [["SYNTHETIC_SECRET", "changed"]],
        "cwd": str(tmp_path / "other"),
        "write": [],
        "read": [],
        "deny_read": ["private"],
        "deny_write": ["protected"],
        "network": "on",
        "local_preview": True,
        "enumerate": [],
        "discovery_deny": ["private"],
    }.items():
        assert identity({**policy, key: value}) != original, key
    helper.write_bytes(b"second helper")
    assert identity(policy) != original


def test_native_verification_rerun_key_requires_same_command_cwd_and_policy(tmp_path):
    from alysis_code.agent.verification import _verification_outcome_key

    arguments = dict(
        root=tmp_path,
        command="npm.cmd test",
        working_directory=".",
        environment_known=False,
        execution_context="windows-mxc-v1:" + "a" * 64,
    )
    original = _verification_outcome_key(**arguments)
    assert original
    for change in [
        {"command": "npm.cmd run build"},
        {"working_directory": "other"},
        {"execution_context": "windows-mxc-v1:" + "b" * 64},
    ]:
        assert _verification_outcome_key(**{**arguments, **change}) != original
    for invalid in [None, "", "a" * 64, "windows-mxc-v1:untrusted", 42]:
        assert _verification_outcome_key(**{**arguments, "execution_context": invalid}) is None


def test_combined_verification_context_keeps_native_and_runner_scope_independent(tmp_path):
    from alysis_code.agent.verification import _verification_outcome_key

    arguments = dict(
        root=tmp_path,
        command="npm.cmd test",
        working_directory=".",
        environment_known=False,
        execution_context="windows-mxc-v1:" + "a" * 64,
        execution_scope="b" * 64,
    )
    original = _verification_outcome_key(**arguments)
    assert original
    for change in [
        {"execution_context": "windows-mxc-v1:" + "c" * 64},
        {"execution_scope": "d" * 64},
        {"execution_context": None},
        {"execution_scope": None},
    ]:
        assert _verification_outcome_key(**{**arguments, **change}) != original


@pytest.mark.parametrize(
    ("dialect", "command", "expected"),
    [
        ("powershell", r"pytest tests\*.py -q", "& 'pytest' 'tests/ένα δύο.py' 'tests/b.py' -q"),
        ("cmd", r"pytest tests\*.py -q", 'pytest "tests/ένα δύο.py" tests/b.py -q'),
        # More than one program, or text only the shell can read, stays as it was written.
        ("powershell", "Get-Content tests/*.py | Measure-Object", None),
        ("powershell", "$env:CI='1'; pytest tests/*.py", None),
        ("cmd", "pytest tests/*.py && echo %CD%", None),
        # Git reads its patterns itself.
        ("powershell", "git diff -- tests/*.py", None),
    ],
)
def test_file_names_are_put_in_as_the_running_shell_quotes_them(
    tmp_path, dialect, command, expected
):
    (tmp_path / "tests").mkdir()
    for name in ("ένα δύο.py", "b.py"):
        (tmp_path / "tests" / name).write_text("")
    expanded = _expand_verification_command_globs(
        command.replace("\\", os.sep), root=tmp_path, dialect=dialect
    )
    if expected is None:
        assert expanded == command
    else:
        assert sorted(expanded) == sorted(expected) and expanded.startswith(expected[:7])


@pytest.mark.parametrize(
    ("dialect", "expected"),
    [
        ("powershell", r"& 'python' -m 'pytest' 'tests\my file.py' -q"),
        (
            "cmd",
            subprocess.list2cmdline([sys.executable, "-m", "pytest", r"tests\my file.py", "-q"]),
        ),
    ],
)
def test_pytest_without_its_program_runs_as_a_module_in_the_same_shell(dialect, expected):
    from alysis_code.verify_gate import _build_pytest_module_fallback_command

    command = r'pytest "tests\my file.py" -q'
    assert _build_pytest_module_fallback_command(command, dialect=dialect) == expected
    with_setting = _build_pytest_module_fallback_command(f"CI=1 {command}", dialect=dialect)
    setting = "$env:CI='1'; " if dialect == "powershell" else 'set "CI=1" & '
    assert with_setting == setting + expected


@pytest.mark.parametrize(
    "words", ["is not recognized as the name of a cmdlet", "δεν αναγνωρίζεται"]
)
def test_a_program_powershell_does_not_find_is_no_failed_test(words):
    from alysis_code.verify_gate import is_execution_layer_failure

    output = f"pytest : {words}\n    + FullyQualifiedErrorId : CommandNotFoundException\n"
    assert is_execution_layer_failure(exit_code=1, output=output)
    assert not is_execution_layer_failure(exit_code=1, output="1 failed in 0.1s")


_NO_CHECKS = (
    "A=1 rd /s /q C:/Users/Μαρία",
    "A=1 diskpart",
    "A=1 git push",
    "A=1 npm publish",
    "A=1 Remove-Item -Recurse -Force src",
    "'C:/Program Files/Git/cmd/git.exe' push",
    "A=1 'C:/Tools/npm.cmd' publish",
    "A=1 python lösche.py",
)


@pytest.mark.parametrize(
    ("command", "powershell", "cmd"),
    [
        (
            "PYTHONPATH='mein Büro' pytest -q 'mein Büro'",
            "$env:PYTHONPATH='mein Büro'; & 'pytest' -q 'mein Büro'",
            'set "PYTHONPATH=mein Büro" & pytest -q "mein Büro"',
        ),
        (
            r"CI=1 A=b pytest tests\a.py",
            r"$env:CI='1'; $env:A='b'; & 'pytest' 'tests\a.py'",
            r'set "CI=1" & set "A=b" & pytest tests\a.py',
        ),
        (
            r"'C:\Users\Νίκος Κ\python.exe' -m pytest -q README.md",
            r"& 'C:\Users\Νίκος Κ\python.exe' -m 'pytest' -q 'README.md'",
            r'"C:\Users\Νίκος Κ\python.exe" -m pytest -q README.md',
        ),
        # What a Windows shell runs, or what only a shell can read, stays as it is.
        ("npm test", "npm test", "npm test"),
        ("A=$HOME pytest", "A=$HOME pytest", "A=$HOME pytest"),
        ("A=1 pytest; del x", "A=1 pytest; del x", "A=1 pytest; del x"),
        ("A=1", "A=1", "A=1"),
        # A word that a shell or a program would read in another way isn't rewritten either.
        ("A='x\"' pytest -q", "$env:A='x\"'; & 'pytest' -q", "A='x\"' pytest -q"),
        ("A=1 pytest -k 'say \"hi\"'", "A=1 pytest -k 'say \"hi\"'", "A=1 pytest -k 'say \"hi\"'"),
        ("A=100%PATH% pytest", "A=100%PATH% pytest", "A=100%PATH% pytest"),
        # Nothing that no check is known by: such a text didn't run before either.
        *((text, text, text) for text in _NO_CHECKS),
    ],
)
def test_the_engines_own_checks_are_spelled_as_the_running_shell_takes_them(
    command, powershell, cmd
):
    from alysis_code.windows_verification_command import spelled_for_windows

    assert spelled_for_windows(command, dialect="powershell") == powershell
    assert spelled_for_windows(command, dialect="cmd") == cmd
    assert spelled_for_windows(command, dialect="posix") == command


@pytest.mark.parametrize("dialect", ["powershell", "cmd"])
@pytest.mark.parametrize("pytest_program", [True, False])
@pytest.mark.parametrize(
    "written",
    ["PYTHONPATH=backend pytest -q backend", "pytest -q tests/*.py", "pytest -q", "CI=1 pytest -q"],
)
def test_a_passed_check_counts_as_passed_however_it_is_spelled(
    tmp_path, monkeypatch, dialect, pytest_program, written
):
    from alysis_code import verify_gate
    from alysis_code.config import AppConfig

    ran = []
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "größe eins.py").write_text("")

    class Runner:
        def __init__(self, **kwargs):
            pass

        def run(self, *, root, cwd, cmd, timeout_s, cancel_check=None):
            ran.append(cmd)
            if not pytest_program and len(ran) == 1:
                missing = "    + FullyQualifiedErrorId : CommandNotFoundException\n"
                return subprocess.CompletedProcess(cmd, 1, "", missing)
            return subprocess.CompletedProcess(cmd, 0, "3 passed in 0.1s\n", "")

    monkeypatch.setattr(verify_gate, "verification_dialect", lambda cfg: dialect)
    monkeypatch.setattr(verify_gate, "HostShellRunner", Runner)
    cfg = AppConfig(model="test")
    cfg.extra_fields["verify_sandbox"] = {"mode": "off"}
    result = verify_gate.run_task_verification(
        root=tmp_path, commands=[written], artifact_path=tmp_path / "out.txt", cfg=cfg
    )
    (command,) = result.command_results
    assert result.all_passed and command.real_execution is True, command
    assert command.command == written and command.fallback_used is not pytest_program
    assert len(ran) == (1 if pytest_program else 2)
    for text in ran:
        assert "*" not in text and not text.startswith(("CI=", "PYTHONPATH="))


def _checked_in_cmd(tmp_path, monkeypatch, written, *, exit_code=0, output="3 passed in 0.1s\n"):
    """The result of one check whose command cmd.exe runs, and the commands that it was given."""
    from alysis_code import verify_gate
    from alysis_code.config import AppConfig

    ran = []

    class Runner:
        def __init__(self, **kwargs):
            pass

        def run(self, *, root, cwd, cmd, timeout_s, cancel_check=None):
            ran.append(cmd)
            return subprocess.CompletedProcess(cmd, exit_code, output, "")

    monkeypatch.setattr(verify_gate, "verification_dialect", lambda cfg: "cmd")
    monkeypatch.setattr(verify_gate, "HostShellRunner", Runner)
    cfg = AppConfig(model="test")
    cfg.extra_fields["verify_sandbox"] = {"mode": "off"}
    result = verify_gate.run_task_verification(
        root=tmp_path, commands=[written], artifact_path=tmp_path / "out.txt", cfg=cfg
    )
    return result, ran


_CHECKS_IN_A_POSIX_SHELL = (
    "bash -lc 'python -m pytest tests/test_cli.py -v'",
    "sh -c 'npm test'",
    "bash.exe -c 'pytest -q tests/größe.py'",
    r"C:\Git\bin\bash.exe -lc 'pytest -q'",
    "bash -lc 'pytest -q -k \"καλημέρα or x\"'",
    "bash -lc \"pytest -q -k 'a or b'\"",
)


@pytest.mark.parametrize("written", _CHECKS_IN_A_POSIX_SHELL)
def test_a_posix_shell_under_cmd_reads_its_single_quotes_itself(tmp_path, monkeypatch, written):
    result, ran = _checked_in_cmd(tmp_path, monkeypatch, written)
    assert result.all_passed and result.command_results[0].real_execution is True
    assert ran == [written]
    assert result.command_results[0].effective_command == written


@pytest.mark.parametrize("exit_code", [1, 2, 127, 255])
@pytest.mark.parametrize("written", _CHECKS_IN_A_POSIX_SHELL)
def test_a_failed_check_in_a_posix_shell_is_never_a_pass(tmp_path, monkeypatch, written, exit_code):
    # Also where its text looks like a pass.
    result, ran = _checked_in_cmd(tmp_path, monkeypatch, written, exit_code=exit_code)
    assert result.status == "failed" and not result.all_passed
    assert not result.command_results[0].ok and ran == [written]


@pytest.mark.parametrize(
    ("written", "output"),
    [
        ("bash -lc 'pytest -q'", "no tests ran in 0.1s\n"),
        ("bash -lc 'ls'", "3 passed\n"),
        ("bash -lc 'echo 3 passed'", "3 passed\n"),
        (r"C:\Git\bin\bash.exe -lc 'echo 3 passed'", "3 passed\n"),
        (r"C:\Git\bin\bash.exe -lc 'ls -la'", "größe.py\n"),
        # A quote inside a word, one left open, and one that is part of a path.
        (r"C:\Git\bin\bash.exe -c echo' 3 passed'", "3 passed\n"),
        (r"C:\Git\bin\bash.exe -c 'echo \'pytest -q'", "3 passed\n"),
        (r"C:\O'Brien\bash.exe -lc 'echo x'", "3 passed\n"),
        ("bash -lc 'pytest -q || true'", "1 failed\n"),
        ("bash -lc 'pytest -q; true'", "1 failed\n"),
        ("bash -lc 'pytest -q", "3 passed\n"),
        # Only a program that reads single quotes itself is given them.
        ("tool -lc 'pytest -q'", "3 passed\n"),
    ],
)
def test_what_proves_nothing_in_a_posix_shell_is_no_pass_under_cmd(
    tmp_path, monkeypatch, written, output
):
    result, _ran = _checked_in_cmd(tmp_path, monkeypatch, written, output=output)
    assert not result.all_passed


@pytest.mark.parametrize(
    ("written", "allowed", "asks"),
    [
        *((written, True, False) for written in _CHECKS_IN_A_POSIX_SHELL),
        ("bash -lc 'pytest -q && npm install'", True, True),
        ("bash -lc 'pytest -q; git push'", True, True),
        ("bash -lc 'mkfs.ext4 x; pytest -q'", False, False),
    ],
)
def test_the_rules_read_a_posix_shell_under_cmd_as_it_is_written(written, allowed, asks):
    from alysis_code.policy import evaluate_shell_command
    from alysis_code.windows_verification_command import (
        readings_for_rules,
        split_literal_windows_command,
    )

    assert readings_for_rules(written, dialect="cmd") == (written,)
    decision = evaluate_shell_command(written, dialect="cmd")
    assert (decision.allowed, decision.needs_confirm) == (allowed, asks)
    # cmd.exe's own reading stays what it was: to it a single quote is a letter.
    if written == "sh -c 'npm test'":
        assert split_literal_windows_command(written, dialect="cmd") == [
            "sh",
            "-c",
            "'npm",
            "test'",
        ]


@pytest.mark.parametrize("dialect", ["powershell", "cmd"])
def test_the_rules_judge_what_runs_as_well_as_what_is_written(dialect):
    from alysis_code.policy import evaluate_shell_command
    from alysis_code.windows_verification_command import readings_for_rules

    def strictest(command):
        decisions = [
            evaluate_shell_command(text, dialect=dialect)
            for text in readings_for_rules(command, dialect=dialect)
        ]
        return all(item.allowed for item in decisions), any(
            item.needs_confirm for item in decisions
        )

    # The setting in front hides nothing that the rules see without it.
    for command in ("make test publish", "npm test && npm publish", "pytest -q tests/größe.py"):
        plain = evaluate_shell_command(command, dialect=dialect)
        assert strictest(f"A=1 {command}") == (plain.allowed, plain.needs_confirm), command


def test_a_word_stays_one_word_for_cmd():
    from alysis_code.windows_verification_command import join_command

    def joined(*words):
        return join_command(list(words), dialect="cmd")

    assert joined("pytest", "a&b") == 'pytest "a&b"'
    assert joined("pytest", "größe|x", "<y>", "a;b", "(c)\\") == (
        'pytest "größe|x" "<y>" "a;b" "(c)\\\\"'
    )
    assert joined("pytest", "tests\\a.py", "mein Büro") == 'pytest tests\\a.py "mein Büro"'
    for word in ("b%PATH%.py", "a!b", "a^b", 'a"b', "a\nb"):
        assert joined("pytest", word) is None, word


def test_file_names_cmd_would_read_leave_the_command_as_written(tmp_path):
    (tmp_path / "a&b&.py").write_text("")
    expanded = _expand_verification_command_globs("pytest *.py", root=tmp_path, dialect="cmd")
    assert expanded == 'pytest "a&b&.py"'
    (tmp_path / "b%PATH%.py").write_text("")
    command = "pytest *.py"
    assert _expand_verification_command_globs(command, root=tmp_path, dialect="cmd") == command
    # Which program runs isn't left to the files that lie there.
    (tmp_path / "tool.exe").write_text("")
    for dialect in ("cmd", "powershell"):
        for command in ("*.exe x", "t?ol.exe *.py"):
            assert (
                _expand_verification_command_globs(command, root=tmp_path, dialect=dialect)
                == command
            )


def _environment(folder, *, python="Scripts/python.exe", home=None):
    """What marks an environment of Python, whatever its folder is called."""
    (folder / python).parent.mkdir(parents=True, exist_ok=True)
    if home is None:
        home = folder.parent / "Python für alle"
        home.mkdir(exist_ok=True)
        (home / "python.exe").write_text("")
    (folder / "pyvenv.cfg").write_text(f"home = {home}\nversion = 3.12.4\n", encoding="utf-8")
    (folder / python).write_text("")
    (folder / python).chmod(0o755)


@pytest.mark.parametrize(
    ("environment", "command", "expected"),
    [
        (".venv", "pytest -q", ".venv"),
        ("Umgebung für Tests", "pytest -q", "Umgebung für Tests"),
        # The project lies in a folder that the check names.
        ("backend/.venv", "PYTHONPATH=backend pytest -q backend", "backend/.venv"),
        ("backend/.venv", "pytest -q backend/tests/größe.py", "backend/.venv"),
        ("backend/.venv", "pytest -q", None),
        ("../elsewhere/.venv", "pytest -q ../elsewhere", None),
        # Not every word can be the name of a file.
        (".venv", f"pytest -k {'größe_or_' * 60}x", ".venv"),
    ],
)
@pytest.mark.parametrize("dialect", ["powershell", "cmd", "posix"])
def test_the_second_try_uses_the_projects_own_python(
    tmp_path, environment, command, expected, dialect
):
    from alysis_code.verify_gate import _fallback_pythons, _usual_python

    root = tmp_path / "project"
    (root / "backend" / "tests").mkdir(parents=True)
    # A folder shared between two systems has both forms.
    _environment(root / environment)
    _environment(root / environment, python="bin/python")
    pythons = _fallback_pythons(root, command, dialect=dialect)
    program = ("bin", "python") if dialect == "posix" else ("Scripts", "python.exe")
    own = [os.path.join(*expected.split("/"), *program)] if expected else []
    assert pythons == [*own, _usual_python(dialect)]


@pytest.mark.parametrize("dialect", ["powershell", "cmd", "posix"])
def test_an_environment_whose_python_is_gone_is_left_alone(tmp_path, dialect):
    """After an upgrade of Python its start ends in an error, which isn't a failed test."""
    from alysis_code.verify_gate import _fallback_pythons, _usual_python

    python = "bin/python" if dialect == "posix" else "Scripts/python.exe"
    old = tmp_path / ".venv"
    _environment(old, python=python, home=tmp_path / "Python312")
    assert _fallback_pythons(tmp_path, "pytest -q", dialect=dialect) == [_usual_python(dialect)]
    # Another one that starts is taken.
    _environment(tmp_path / "Umgebung", python=python)
    assert _fallback_pythons(tmp_path, "pytest -q", dialect=dialect) == [
        os.path.join("Umgebung", *python.split("/")),
        _usual_python(dialect),
    ]
    if os.name != "nt" and dialect == "posix":
        # Unpacked without the right to run it.
        (tmp_path / "Umgebung" / python).chmod(0o644)
        assert _fallback_pythons(tmp_path, "pytest -q", dialect=dialect) == [_usual_python(dialect)]


def test_an_environment_that_a_link_leads_out_to_is_not_the_projects(tmp_path):
    from alysis_code.verify_gate import _fallback_pythons

    (tmp_path / "project").mkdir()
    _environment(tmp_path / "other")
    try:
        (tmp_path / "project" / ".venv").symlink_to(tmp_path / "other", target_is_directory=True)
    except OSError:
        pytest.skip("this account may not make links")
    assert _fallback_pythons(tmp_path / "project", "pytest", dialect="cmd") == [sys.executable]


@pytest.mark.parametrize("own_has_pytest", [True, False])
def test_an_environment_without_pytest_leaves_the_check_to_the_usual_python(
    tmp_path, monkeypatch, own_has_pytest
):
    from alysis_code import verify_gate
    from alysis_code.config import AppConfig

    _environment(tmp_path / "Umgebung")
    ran = []

    class Runner:
        def __init__(self, **kwargs):
            pass

        def run(self, *, root, cwd, cmd, timeout_s, cancel_check=None):
            ran.append(cmd)
            if len(ran) == 1:
                return subprocess.CompletedProcess(
                    cmd, 1, "", "FullyQualifiedErrorId : CommandNotFoundException"
                )
            if len(ran) == 2 and not own_has_pytest:
                return subprocess.CompletedProcess(
                    cmd, 1, "", "C:\\x\\python.exe: No module named pytest\n"
                )
            return subprocess.CompletedProcess(cmd, 0, "1 passed in 0.1s\n", "")

    monkeypatch.setattr(verify_gate, "verification_dialect", lambda cfg: "powershell")
    monkeypatch.setattr(verify_gate, "HostShellRunner", Runner)
    cfg = AppConfig(model="test")
    cfg.extra_fields["verify_sandbox"] = {"mode": "off"}
    result = verify_gate.run_task_verification(
        root=tmp_path, commands=["pytest -q"], artifact_path=tmp_path / "out.txt", cfg=cfg
    )
    assert result.all_passed
    own = os.path.join("Umgebung", "Scripts", "python.exe")
    expected = ["pytest -q", f"& '{own}' -m 'pytest' -q", "& 'python' -m 'pytest' -q"]
    assert ran == (expected[:2] if own_has_pytest else expected)


_RECORD = """python.exe : C:\\Users\\Μαρία Κ\\AppData\\Local\\Programs\\Python\\python.exe: No module
named pytest
In Zeile:2 Zeichen:1
+ & 'python' -m 'pytest' -q
+ ~~~~~~~~~~~~~~~~~~~~~~~~~
    + CategoryInfo          : NotSpecified: (C:\\Users...med pytest:String) [], RemoteException
    + FullyQualifiedErrorId : NativeCommandError
"""
# As Windows PowerShell 5.1 wrote it on a PC.
_SHORT_RECORD = "\r\n".join(
    [
        "python.exe : C:\\kw\\Übung\\.venv\\Scripts\\python.exe: No module named pytest",
        "At line:2 char:6",
        "+ ... .ToString(); $r = & .\\.venv\\Scripts\\python.exe -m pytest 2>&1 | Out-S ...",
        "+                 ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~",
        "    + CategoryInfo          : NotSpecified: (C:\\kw...le named pytest:String) [], "
        "RemoteException",
        "    + FullyQualifiedErrorId : NativeCommandError",
        " ",
        "",
    ]
)


@pytest.mark.parametrize(
    ("command", "output", "ran"),
    [
        (r"& 'C:\x\python.exe' -m 'pytest' -q", r"C:\x\python.exe: No module named pytest", False),
        ("python -m unittest2 -v", "/usr/bin/python: No module named unittest2", False),
        ("& 'python' -m 'pytest' -q", _RECORD, False),
        ("python -m pytest", _SHORT_RECORD, False),
        # The same words as the output of a test that did run.
        (
            "python -m pytest",
            "F [100%]\n---- Captured stderr call ----\n/x/python: No module named pytest\n"
            "1 failed in 0.1s",
            True,
        ),
        ("python -m pytest", "F [100%]\n" + _RECORD + "1 failed in 0.1s", True),
        # Tests that miss a module did run.
        ("python -m pytest", "E   ModuleNotFoundError: No module named 'größe'\n1 error", True),
        ("python -m pytest", "E   ModuleNotFoundError: No module named 'pytest'\n1 error", True),
        ("python check.py", "python: No module named pytest", True),
    ],
)
def test_a_python_without_the_module_ran_no_check(command, output, ran):
    from alysis_code.verify_gate import assess_verification_command_execution

    result = assess_verification_command_execution(command=command, exit_code=1, output=output)
    assert (result.non_execution_reason == "execution_layer_failure") is not ran


@pytest.mark.parametrize("output", ["/x/python: No module named pytest\n", _SHORT_RECORD])
def test_a_shell_that_ends_with_0_turns_a_missing_module_into_no_pass(output):
    from alysis_code.verify_gate import (
        VerifyCommandResult,
        assess_verification_command_execution,
    )

    ran = assess_verification_command_execution(
        command="python -m pytest", exit_code=0, output=output
    )
    result = VerifyCommandResult(
        command="python -m pytest",
        exit_code=0,
        output=output,
        real_execution=ran.real_execution,
        non_execution_reason=ran.non_execution_reason,
    )
    assert ran.real_execution is False
    assert result.status.value != "passed"


def test_a_check_that_could_not_run_says_so_and_is_no_pass(tmp_path):
    from alysis_code.verify_gate import VerifyCommandResult, VerifyRunResult

    def summary(*items):
        result = VerifyRunResult(
            commands=[item.command for item in items],
            command_results=list(items),
            artifact_path=tmp_path / "out.txt",
        )
        assert not result.all_passed and result.status == "failed"
        return result.summary

    missing = VerifyCommandResult(
        command="pytest -q",
        exit_code=1,
        output="",
        real_execution=False,
        non_execution_reason="execution_layer_failure",
    )
    failed = VerifyCommandResult(command="mypy .", exit_code=1, output="")
    assert summary(missing).startswith("verification could not run (0/1)")
    assert summary(missing, failed) == "verification failed (0/2); failed: pytest -q, mypy ."
