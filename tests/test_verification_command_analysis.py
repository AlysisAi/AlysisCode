from __future__ import annotations

import json
import shlex
from pathlib import Path

import pytest

from alysis_code.agent.acceptance_contract import capture_acceptance_workspace_snapshot
from alysis_code.verification_command_analysis import analyze_verification_command


def test_long_inline_python_verifier_is_not_treated_as_checker_path(tmp_path: Path) -> None:
    snippet = "; ".join(["assert True"] * 40)
    command = "python -c " + shlex.quote(snippet)

    analysis = analyze_verification_command(command, trusted=True, workspace_root=tmp_path)
    snapshot = capture_acceptance_workspace_snapshot(
        root=tmp_path,
        effective_verification_commands=[command],
    )

    assert len(snippet.encode()) > 255
    assert analysis.uses_opaque_inline_code is True
    assert analysis.checker_entrypoint_paths == ()
    assert snapshot.preexisting_checker_paths == frozenset()


@pytest.mark.parametrize("options", ["-ec", "-euc"])
def test_long_inline_shell_verifier_is_not_treated_as_checker_path(
    tmp_path: Path,
    options: str,
) -> None:
    snippet = "true " * 80
    command = f"sh {options} " + shlex.quote(snippet)

    analysis = analyze_verification_command(command, trusted=True, workspace_root=tmp_path)
    snapshot = capture_acceptance_workspace_snapshot(
        root=tmp_path,
        effective_verification_commands=[command],
    )

    assert len(snippet.encode()) > 255
    assert analysis.uses_opaque_inline_code is False
    assert analysis.checker_entrypoint_paths == ()
    assert snapshot.preexisting_checker_paths == frozenset()


@pytest.mark.parametrize(
    "command",
    [
        "python -I -c 'assert True'",
        "python3.12 -c 'assert True'",
        "python -W ignore -c 'assert True'",
        "node --eval 'process.exit(0)'",
        "ruby -w -e 'exit 0'",
        "ruby -we 'exit 0'",
        "Rscript --expression 'stopifnot(TRUE)'",
    ],
)
def test_interpreter_inline_code_has_no_checker_entrypoint(command: str) -> None:
    analysis = analyze_verification_command(command, trusted=True)

    assert analysis.uses_opaque_inline_code is True
    assert analysis.checker_entrypoint_paths == ()


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("python checks/verify.py", ("checks/verify.py",)),
        ("node --check scripts/check.js", ("scripts/check.js",)),
        ("ruby -w scripts/check.rb", ("scripts/check.rb",)),
        ("ruby -Ke scripts/check.rb", ("scripts/check.rb",)),
        ("Rscript scripts/check.R", ("scripts/check.R",)),
        ("sh -eu checks/verify.sh", ("checks/verify.sh",)),
    ],
)
def test_interpreter_script_keeps_checker_entrypoint(
    command: str,
    expected: tuple[str, ...],
) -> None:
    analysis = analyze_verification_command(command, trusted=True)

    assert analysis.uses_opaque_inline_code is False
    assert analysis.checker_entrypoint_paths == expected


@pytest.mark.parametrize(
    "command",
    [
        "uv run python -c 'assert True'",
        "env MODE=test node --eval 'process.exit(0)'",
        "env PYTHON=/usr/bin/python python -c 'assert True'",
        "timeout 5 ruby -e 'exit 0'",
        "sh -ec \"python -c 'assert True'\"",
        "bash -o pipefail -c \"python -c 'assert True'\"",
        "bash -O extglob -c \"python -c 'assert True'\"",
        "sh -o errexit -c \"python -c 'assert True'\"",
        "zsh -o errexit -c \"python -c 'assert True'\"",
    ],
)
def test_opaque_inline_code_property_handles_versions_and_wrappers(command: str) -> None:
    analysis = analyze_verification_command(command, trusted=True)

    assert analysis.uses_opaque_inline_code is True


@pytest.mark.parametrize(
    "command",
    [
        "sh -c 'python repro.py'",
        "bash -lc 'pytest tests/repro.py::test_case -q'",
        "bash -o pipefail checks/verify.sh",
        "bash -O extglob checks/verify.sh",
        "sh -o errexit checks/verify.sh",
        "zsh -o errexit checks/verify.sh",
        "python3.12 checks/verify.py",
        "timeout 5 python3.12 repro.py",
    ],
)
def test_shell_and_unknown_wrappers_around_scripts_are_not_opaque(command: str) -> None:
    analysis = analyze_verification_command(command, trusted=True)

    assert analysis.uses_opaque_inline_code is False


@pytest.mark.parametrize(
    "command",
    [
        "node --input-type=module -e \"import assert from 'node:assert/strict'; "
        "import { słownie } from './src/kwota.js'; assert.equal(słownie(2), 'dwa złote');\"",
        "node -e \"const assert = require('assert'); assert(1 + 1 === 2)\"",
        "node -r ./przygotuj.js --eval=\"require('assert').ok(true); assert.strict.equal(1, 1)\"",
        'cd pakiet && node -p "assert.deepEqual([1], [1])"',
    ],
)
def test_a_short_node_script_that_asserts_is_a_check(command: str) -> None:
    analysis = analyze_verification_command(command)

    assert analysis.command_family == "assertion:node_snippet"
    assert analysis.is_valid_verifier
    assert not analysis.rejection_reason


@pytest.mark.parametrize(
    "command",
    [
        'node -e "console.assert(suma([]) === 1)"',
        "node -e \"console.log('zażółć')\"",
        'node -e "const reassert = f; reassert(1)"',
        "node wynik.js 'assert(true)'",
    ],
)
def test_a_node_script_that_fails_on_nothing_is_no_check(command: str) -> None:
    assert not analyze_verification_command(command).is_valid_verifier


@pytest.mark.parametrize(
    "command",
    [
        "python -c 'from preise import brutto\nassert brutto(100) == 119'",
        'python3 -c "import τιμές\nif True:\n    assert τιμές.σύνολο() == 7"',
        "cd web && python -c 'import seite\nassert seite.titel'",
        "bash -lc 'python -c \"import a\nassert a.b\"'",
        "python - <<'PY'\nimport somma\nassert somma.leggi('fatture') == 12\nPY",
        "PYTHONPATH=src python3 <<\"FIN\"\nimport a\nassert a.b, 'κακό'\nFIN",
        "python - <<PY\nimport a\nassert a.b\nPY",
        "node - <<'JS'\nconst assert = require('assert');\nassert.equal(suma(1, 2), 3);\nJS",
    ],
)
def test_a_check_written_over_several_lines_is_a_check(command: str) -> None:
    analysis = analyze_verification_command(command)

    assert analysis.is_valid_verifier
    assert analysis.original_command == analysis.normalized_command == command


@pytest.mark.parametrize(
    "command",
    [
        # More than one command: the last one decides the exit code.
        "python -c 'assert False'\ntrue",
        "bash -c 'pytest -q\ntrue'",
        "python - <<'PY'\nassert False\nPY\ntrue",
        "python - <<'PY'\nassert False\nPY\ntrue\nPY",
        # The shell fills in the text first.
        "python - <<PY\nassert $(rm -r x)\nPY",
        # Nothing in it can fail on a wrong result.
        "python - <<'PY'\nimport a\nprint(a.b)\nPY",
        "python -c 'print(\"assert ok\")\n# assert nothing'",
        "cat <<'PY'\nassert False\nPY",
        "pytest <<'PY'\nassert False\nPY",
    ],
)
def test_several_lines_do_not_make_a_check(command: str) -> None:
    assert not analyze_verification_command(command).is_valid_verifier


def test_a_program_in_a_here_document_is_no_path() -> None:
    command = "python - <<'PY'\nassert open('tests/check.py')\nPY"

    assert analyze_verification_command(command, trusted=True).uses_opaque_inline_code


@pytest.mark.parametrize("runner", ["npm run", "pnpm run", "yarn", "yarn run", "bun run"])
@pytest.mark.parametrize("script", ["check:sum", "lint:styles", "verify:τιμές", "test:unit"])
def test_a_projects_own_name_behind_a_checks_name_is_that_check(runner, script) -> None:
    analysis = analyze_verification_command(f"{runner} {script}", trusted=False)
    assert analysis.is_valid_verifier
    assert analysis.command_family == f"{runner.split()[0]}:{script.partition(':')[0]}"


@pytest.mark.parametrize(
    "body, checks",
    [
        ("node prüfungen/tests/summe.js", True),
        ("vitest run", True),
        ("tsc --noEmit && node --test", True),
        ("npm run check:sum", True),
        ("echo fertig", False),
        ("node server.js", False),
        ("node --test || true", False),
        ("node --test | cat", False),
        ("node --test; exit 0", False),
        ("node --test\ntrue", False),
        ("node --test\r\ntrue", False),
        ("npm run έλεγχος", False),
        ("", False),
        (["node --test"], False),
    ],
)
def test_a_script_in_any_language_is_a_check_when_it_starts_one(tmp_path, body, checks) -> None:
    web = tmp_path / "web"
    web.mkdir()
    (web / "package.json").write_text(
        json.dumps({"scripts": {"έλεγχος": body}}, ensure_ascii=False), encoding="utf-8"
    )

    def known(command: str, root: Path | None) -> bool:
        analysis = analyze_verification_command(command, trusted=False, workspace_root=root)
        return analysis.is_valid_verifier

    assert known("npm run έλεγχος", web) is checks
    assert known("cd web && npm run έλεγχος", tmp_path) is checks
    # Nothing is known without the file, or about a script it doesn't have.
    assert not known("npm run έλεγχος", None)
    assert not known("npm run έλεγχος", tmp_path)
    assert not known("npm run 檢查", web)


@pytest.mark.parametrize(
    "text",
    ["", "[]", "{", '{"scripts": []}', "[" * 100_000],
    # The text itself would be too long a name for Windows.
    ids=["empty", "a list", "cut off", "scripts as a list", "nested too deep"],
)
def test_a_damaged_package_file_says_nothing_about_its_scripts(tmp_path, text) -> None:
    (tmp_path / "package.json").write_text(text, encoding="utf-8")
    analysis = analyze_verification_command(
        "npm run έλεγχος", trusted=False, workspace_root=tmp_path
    )
    assert not analysis.is_valid_verifier


@pytest.mark.parametrize(
    ("command", "family"),
    [
        ("python -B -c 'from größe import wert; assert wert == 2'", "assertion:python_snippet"),
        ("python3.12 -Bc 'assert größe()'", "assertion:python_snippet"),
        ("python -X utf8 -W error -I -c 'assert größe()'", "assertion:python_snippet"),
        (r'"C:\Python 3\python.exe" -B -c "assert größe()"', "assertion:python_snippet"),
        ("python -B -m pytest -q", "pytest"),
        ("python -W error -m unittest", "unittest"),
        # These switches take every assert out of the code, so such a check can't fail.
        ("python -O -c 'assert größe()'", None),
        ("python -BO -c 'assert größe()'", None),
        ("PYTHONOPTIMIZE=1 python -B -c 'assert größe()'", None),
        ("env WERT=ä PYTHONOPTIMIZE=2 python3 -c 'assert größe()'", None),
        ("PYTHONOPTIMIZE=ja python3 -c 'assert größe()'", None),
        ("PYTHONOPTIMIZE= python3 -c 'assert größe()'", "assertion:python_snippet"),
        ("PYTHONOPTIMIZE=0 python3 -c 'assert größe()'", "assertion:python_snippet"),
        ("python -B -c 'x = größe()'", None),
    ],
)
def test_switches_of_python_leave_a_check_the_check_it_is(command, family):
    assert analyze_verification_command(command).command_family == family
