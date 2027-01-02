"""What an engine started ahead of time does before its first chat (session.prepare)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from alysis_code.ide import session_preparation

SRC = Path(__file__).resolve().parents[1] / "src"

# One engine process: prepare (or not), open a session, and name what that loaded.
_ENGINE = """
import io, json, os, sys
from alysis_code.ide.stdio_bridge import StdioBridge

folder, prepare = sys.argv[1], sys.argv[2] == "yes"
out = io.StringIO()
bridge = StdioBridge(stdin=io.StringIO(), stdout=out)

def ask(method, params):
    bridge.process_line(json.dumps(
        {"protocol_version": "1", "id": method, "method": method, "params": params}) + "\\n")
    answers = [json.loads(line) for line in out.getvalue().splitlines()]
    return next(one for one in answers if one.get("id") == method)

if prepare:
    assert ask("session.prepare", {})["result"] == {"prepared": True}
before = set(sys.modules)
answer = ask("session.create", {"workspace": folder, "mode": "review", "session_id": "first",
    "session_dir": folder + "/log", "model": "stand-in", "base_url": "http://127.0.0.1:9/v1"})
loaded = sorted(n for n in set(sys.modules) - before if n.startswith("alysis_code"))
sys.stderr.write(json.dumps({"ok": answer["ok"], "loaded": loaded}))
bridge.close()
"""


def _first_session(tmp_path: Path, *, prepare: bool) -> dict:
    environment = {
        **os.environ,
        "PYTHONPATH": str(SRC),
        "ALYSIS_CONFIG_DIR": str(tmp_path / "config"),
        "ALYSIS_API_KEY": "fixture-key",
    }
    done = subprocess.run(
        [sys.executable, "-c", _ENGINE, str(tmp_path), "yes" if prepare else "no"],
        env=environment,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stderr.splitlines()[-1])


def test_a_prepared_engine_loads_none_of_its_modules_for_the_first_session(tmp_path):
    """A module named here is loaded while the person waits: add it to _MODULES."""
    assert _first_session(tmp_path, prepare=True) == {"ok": True, "loaded": []}
    unprepared = _first_session(tmp_path, prepare=False)
    assert unprepared["ok"] and len(unprepared["loaded"]) > 50


def test_the_check_of_the_tools_loads_nothing_beside_the_requests(tmp_path):
    """It runs in a second thread on Windows. Up to where another system stops, it does here too."""
    program = """
import json, os, platform, sys
from contextlib import suppress
from pathlib import Path
from alysis_code.ide import session_preparation

session_preparation._check_command_tools = lambda: None
session_preparation.prepare_for_sessions()
before = set(sys.modules)
platform.system, platform.machine = (lambda: "Windows"), (lambda: "AMD64")
from alysis_code import windows_mxc, windows_sandbox, windows_toolchain
windows_sandbox.host_execution_policy = lambda _program: None
check = windows_mxc.resolve_helper
def resolve():
    with suppress(Exception):
        check()
windows_mxc.resolve_helper = resolve
with suppress(Exception):
    windows_mxc.prepare_command_tools()
print(json.dumps(sorted(n for n in set(sys.modules) - before if n.startswith("alysis_code"))))
"""
    done = subprocess.run(
        [sys.executable, "-c", program],
        env={**os.environ, "PYTHONPATH": str(SRC), "ALYSIS_CONFIG_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == []


def test_what_cannot_be_prepared_is_left_to_where_it_is_needed(monkeypatch):
    asked = []

    def refuse(name):
        asked.append(name)
        raise ImportError(name)

    monkeypatch.setattr(session_preparation, "import_module", refuse)
    session_preparation.prepare_for_sessions()
    assert len(asked) == len(session_preparation._MODULES)


@pytest.mark.parametrize(
    ("backend", "expected"), [("windows-mxc", ["checked"]), ("host", []), (None, [])]
)
def test_the_sandbox_tools_are_checked_only_where_commands_use_them(monkeypatch, backend, expected):
    from types import SimpleNamespace

    from alysis_code import sandbox_runner, windows_mxc

    checked = []
    monkeypatch.setattr(
        sandbox_runner,
        "select_shell_sandbox_backend",
        lambda _settings, **_kw: SimpleNamespace(backend=backend),
    )
    monkeypatch.setattr(windows_mxc, "prepare_command_tools", lambda: checked.append("checked"))
    session_preparation._check_command_tools()
    assert checked == expected


def test_the_tools_are_asked_as_a_command_asks_them(monkeypatch, tmp_path):
    from alysis_code import windows_mxc, windows_sandbox, windows_toolchain

    asked = []
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    monkeypatch.setattr(windows_mxc, "resolve_helper", lambda: asked.append("helper"))
    monkeypatch.setattr(windows_toolchain, "installed_tools", lambda: asked.append("tools"))
    monkeypatch.setattr(windows_sandbox, "host_execution_policy", asked.append)
    windows_mxc.prepare_command_tools()
    assert asked == [
        "helper",
        "tools",
        tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe",
    ]
