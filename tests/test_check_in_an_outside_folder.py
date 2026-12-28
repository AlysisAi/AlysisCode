"""A check never fails only because it was started where it cannot open its own files."""

from __future__ import annotations

import io
import sys
from types import SimpleNamespace

import pytest
from rich.console import Console
from test_approval_review import _reviewer, _Surface

from alysis_code.agent.scoped_access import ScopedAccess
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.agent.verification import TurnExecutionState, _record_tool_effect
from alysis_code.config import AppConfig
from alysis_code.host_file_policy import HostFilePolicy
from alysis_code.project_folders import folder_scope
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.surface import ApprovalDecision
from alysis_code.verify_gate import VerifyError


@pytest.fixture
def places(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "private-config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "private-data"))
    chat, outside = tmp_path / "chat", tmp_path / "Τιμές  価格"
    chat.mkdir()
    outside.mkdir()
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="seatbelt"),
    )
    return chat, outside


def _access(chat, *, allow=True, settings=None):
    return ScopedAccess(
        root=chat,
        settings=settings or ShellSandboxSettings(backend="seatbelt"),
        enabled=True,
        policy=HostFilePolicy((), ()),
        approve=lambda request: ApprovalDecision(allow),
        record=lambda *event: None,
    )


@pytest.mark.parametrize("kind", ["read_folders", "write_folders"])
@pytest.mark.parametrize(
    "check",
    [
        'python -m unittest discover -s "{folder}" -p test_prices.py -v',
        'pytest --rootdir="{folder}" -q',
        'pytest "{folder}/tests/test_prices.py::test_vat"',
        'cd "{folder}" && node --test',
        'npm --prefix "../{name}" test',
        'PYTHONPATH="{folder}/src" pytest -q',
        'env LANG=C python -m pytest "{folder}"',
    ],
)
def test_a_folder_that_needed_an_approval_is_out_of_reach_of_a_check(places, kind, check):
    chat, outside = places
    access = _access(chat)
    command = check.format(folder=outside.as_posix(), name=outside.name)
    # Nothing is known about the folder yet, so nothing is claimed about it.
    assert access.folder_out_of_reach([command]) is None
    access.prepare({kind: [str(outside)]}, command="run the tests", tool="shell_run")
    assert access.folder_out_of_reach(["pytest -q", command]) == outside


def test_what_a_check_can_use_stays_allowed(places):
    chat, outside = places
    (chat / "tests").mkdir()
    beside = outside.parent / "beside"
    beside.mkdir()
    access = _access(chat)
    access.prepare({"write_folders": [str(outside)]}, command="run", tool="shell_run")
    for command in (
        "pytest -q",
        f'pytest "{(chat / "tests").as_posix()}"',
        f'pytest "{beside.as_posix()}"',
        # The program, not what it checks: tool folders are readable for every command.
        f'"{outside.as_posix()}/bin/pytest" -q',
        f'PYTHONPATH=src "{outside.as_posix()}/bin/pytest" -q',
        f'cd tests && "{outside.as_posix()}/bin/pytest"',
        f'env LANG=C "{outside.as_posix()}/bin/python" -m pytest',
        f"pytest -k {outside.name.split()[0]}",
        "pytest 'unbalanced",
    ):
        assert access.folder_out_of_reach([command]) is None, command
    check = f'pytest "{outside.as_posix()}"'
    assert access.folder_out_of_reach([check]) == outside
    with folder_scope(chat, [str(outside)]):  # The person made it part of the project.
        assert access.folder_out_of_reach([check]) is None


def test_a_refused_request_says_nothing_about_the_folder(places):
    chat, outside = places
    access = _access(chat, allow=False)
    with pytest.raises(Exception, match="sandbox_access"):
        access.prepare({"write_folders": [str(outside)]}, command="run", tool="shell_run")
    assert access.folder_out_of_reach([f'pytest "{outside.as_posix()}"']) is None


@pytest.mark.parametrize("code_is_fixed", [True, False])
def test_the_result_says_whether_the_code_works(places, monkeypatch, code_is_fixed):
    """Tests, a fix, a check that cannot open the files, the tests again."""
    chat, outside = places
    this_system = sys.platform

    class Runner(HostShellRunner):
        additional_workspace_roots = ()

        def run(self, **kwargs):
            with monkeypatch.context() as real:
                real.setattr(sys, "platform", this_system)
                return super().run(**kwargs)

    def granted(folders):
        runner = Runner()
        object.__setattr__(runner, "additional_workspace_roots", folders)
        return runner

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.build_shell_runner_from_settings",
        lambda settings, *a, **k: granted(settings.additional_workspace_roots),
    )
    # As in the real sandbox: the same command with the same folders is the same run.
    monkeypatch.setattr(
        "alysis_code.tools.shell.execution_scope_fingerprint", lambda runner: "a" * 64
    )
    (outside / "prices.py").write_text("def total(price):\n    return price\n", encoding="utf-8")
    (outside / "test_prices.py").write_text(
        "import unittest\nfrom prices import total\n"
        "class Prices(unittest.TestCase):\n"
        "    def test_total(self):\n        self.assertEqual(total(10), 12)\n",
        encoding="utf-8",
    )
    allow = {"decision": "allow", "risk": "low", "reason": "The user asked for it."}
    reviewer, _, store = _reviewer(chat, [allow] * 6, user_message=f"Fix {outside}")
    tools = build_tools(
        root=chat,
        console=Console(file=io.StringIO()),
        surface=_Surface(allow=True),
        store=store,
        mode="auto",
        yes=False,
        cfg=AppConfig(model="unused"),
        shell_runner=Runner(),
        runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
        approval_reviewer=reviewer,
        verification_enabled=True,
    )
    assert "check a folder elsewhere with shell_run" in str(tools["verify_run"].as_openai_tool())
    state = TurnExecutionState(execution_requested=True)

    def call(tool, args):
        try:
            result, status = tools[tool].run(args), "ok"
        except VerifyError as error:
            result, status = {"error": str(error)}, "failed"
        _record_tool_effect(
            root=chat,
            state=state,
            tool_name=tool,
            arguments=args,
            status=status,
            result=result,
            known_verification_commands=[],
            scope_environment_known=False,
        )
        return result

    tests = {
        "cmd": "python -B -m unittest -v test_prices.py",
        "cwd": str(outside),
        "permissions": {"write_folders": [str(outside)], "reason": "Run the tests"},
    }
    assert call("shell_run", tests)["exit_code"] == 1
    if code_is_fixed:
        (outside / "prices.py").write_text(
            "def total(price):\n    return price * 1.2\n", encoding="utf-8"
        )
    refused = call(
        "verify_run",
        {
            "commands": [
                f'python -m unittest discover -s "{outside.as_posix()}" -p test_prices.py -v'
            ]
        },
    )
    assert "did not run" in refused["error"] and str(outside) in refused["error"]
    # Only the tests that really failed are open; the check that never ran is not.
    assert len(state.observed_verification_failures) == 1
    call("shell_run", tests)
    assert state.last_verification_passed is code_is_fixed
    assert bool(state.observed_verification_failures) is not code_is_fixed
