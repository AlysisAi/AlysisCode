"""Tests for the small process helpers: non-interactive defaults and liveness.

Runnable two ways:

    python3 tests/test_process_basics.py     # standalone, stdlib only
    pytest tests/test_process_basics.py

The module under test is loaded directly from its file path so that importing
it never executes ``alysis_code/__init__`` or any of the package's
dependency-heavy import chain. That keeps these tests runnable in a bare
interpreter with no third-party packages installed.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path

_MODULE_PATH = Path(__file__).resolve().parent.parent / "src" / "alysis_code" / "process_basics.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("_process_basics", _MODULE_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise RuntimeError(f"cannot load {_MODULE_PATH}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sp = _load_module()


class TestPidAlive(unittest.TestCase):
    def test_pid_alive_tracks_a_real_process(self) -> None:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            self.assertTrue(sp.pid_alive(proc.pid))
        finally:
            proc.kill()
            proc.wait(timeout=5)
        self.assertFalse(sp.pid_alive(-1))
        self.assertFalse(sp.pid_alive(0))
        self.assertFalse(sp.pid_alive("123"))


class TestNonInteractiveDefaults(unittest.TestCase):
    def test_all_required_defaults_are_present(self) -> None:
        applied = sp.apply_non_interactive_defaults({})
        self.assertEqual(applied["DEBIAN_FRONTEND"], "noninteractive")
        self.assertEqual(applied["GIT_TERMINAL_PROMPT"], "0")
        self.assertEqual(applied["PIP_NO_INPUT"], "1")

    def test_existing_values_are_never_overridden(self) -> None:
        applied = sp.apply_non_interactive_defaults({"DEBIAN_FRONTEND": "dialog"})
        self.assertEqual(applied["DEBIAN_FRONTEND"], "dialog")
        self.assertEqual(applied["GIT_TERMINAL_PROMPT"], "0")

    def test_unrelated_environment_is_preserved_and_input_is_not_mutated(self) -> None:
        env = {"PATH": "/usr/bin"}
        applied = sp.apply_non_interactive_defaults(env)
        self.assertEqual(applied["PATH"], "/usr/bin")
        self.assertEqual(env, {"PATH": "/usr/bin"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
