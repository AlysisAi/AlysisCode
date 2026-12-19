from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from alysis_code import cli as cli_mod
from alysis_code.cli import app as alysis_app
from alysis_code.sandbox_doctor import (
    BubblewrapInstallPlan,
    BubblewrapInstallResult,
    SandboxCheck,
    SandboxDiagnostic,
)


def test_native_capabilities_needs_no_setup_or_configuration(tmp_path, monkeypatch):
    from alysis_code import windows_sandbox as native

    def forbidden():
        raise AssertionError("capabilities must not probe or install a helper")

    monkeypatch.setattr(native, "resolve_helper", forbidden)
    monkeypatch.setattr(cli_mod, "load_config", forbidden)
    result = CliRunner().invoke(alysis_app, ["sandbox", "native-capabilities"], env=_env(tmp_path))
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["contract"] == "alysis.windows-sandbox.capabilities"
    assert payload["schema_version"] == 1
    assert payload["protocol"] == 3
    assert payload["security_revision"] == 6
    assert payload["platforms"] == ["win32-x64"]
    assert payload["network_modes"] == ["off", "on"]
    assert payload["features"]["durable_services"] is False
    assert "ready" not in payload
    assert "installed" not in payload


def _env(tmp_path: Path) -> dict[str, str]:
    return {
        "ALYSIS_CONFIG_DIR": os.fspath(tmp_path / "cfg"),
        "ALYSIS_DATA_DIR": os.fspath(tmp_path / "data"),
        "ALYSIS_API_KEY": "",
        "OPENAI_API_KEY": "",
    }


def test_mxc_capabilities_is_separate_and_cannot_claim_setup_readiness(tmp_path, monkeypatch):
    from alysis_code import windows_mxc
    from alysis_code.windows_mxc_contract import engine_capabilities

    def forbidden():
        raise AssertionError("capabilities must not load configuration or execute a helper")

    monkeypatch.setattr(windows_mxc, "resolve_helper", forbidden)
    monkeypatch.setattr(cli_mod, "load_config", forbidden)
    result = CliRunner().invoke(alysis_app, ["sandbox", "mxc-capabilities"], env=_env(tmp_path))
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload == engine_capabilities()
    assert payload["desktop_activation"] == "signed-beta-or-local-candidate"
    assert payload["qualification"] == "prototype-unqualified"
    assert not ({"ready", "installed"} & payload.keys())


_BWRAP_MISSING_STEP = (
    "Install Bubblewrap (`bwrap`), or run `alysis setup sandbox` to install it, "
    "then run `alysis doctor sandbox`."
)
_PLAN = BubblewrapInstallPlan(
    manager="apt-get",
    command=("sudo", "apt-get", "install", "-y", "bubblewrap"),
    display="sudo apt-get install -y bubblewrap",
)


def _diagnostic(
    *,
    ready: bool = False,
    checks: tuple[SandboxCheck, ...] | None = None,
    next_steps: tuple[str, ...] | None = None,
) -> SandboxDiagnostic:
    return SandboxDiagnostic(
        ready=ready,
        status="ready" if ready else "not_ready",
        configured_mode="strict",
        configured_backend="auto",
        selected_backend="bwrap" if ready else "none",
        checks=checks or (SandboxCheck("bubblewrap", "missing", "bwrap was not found on PATH."),),
        next_steps=next_steps or (_BWRAP_MISSING_STEP,),
    )


def _ready_diagnostic() -> SandboxDiagnostic:
    return _diagnostic(
        ready=True,
        checks=(
            SandboxCheck("bubblewrap", "ok", "/usr/bin/bwrap"),
            SandboxCheck("sandbox smoke test", "ok", "command executed in sandbox"),
        ),
        next_steps=("Sandbox is ready.",),
    )


def test_doctor_sandbox_reports_beginner_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_diagnose_sandbox(_cfg, *, include_smoke: bool):
        assert include_smoke is True
        return _diagnostic()

    monkeypatch.setattr(cli_mod, "diagnose_sandbox", fake_diagnose_sandbox)

    result = CliRunner().invoke(
        alysis_app,
        ["doctor", "sandbox", "--env"],
        env=_env(tmp_path),
    )

    assert result.exit_code == 1
    assert "Alysis Code needs a safe runner" in result.output
    assert "alysis setup sandbox" in result.output
    assert "ALYSIS_SHELL_SANDBOX_MODE" in result.output
    assert "docker" not in result.output.lower()


def test_native_doctor_labels_preview(tmp_path, monkeypatch):
    diagnostic = replace(
        _diagnostic(ready=True, checks=(SandboxCheck("native launch", "ok", "verified"),)),
        status="experimental_ready",
        configured_backend="windows-native",
        selected_backend="windows-native",
    )
    monkeypatch.setattr(cli_mod, "diagnose_sandbox", lambda *_args, **_kwargs: diagnostic)
    result = CliRunner().invoke(alysis_app, ["sandbox", "doctor", "--smoke"], env=_env(tmp_path))
    assert result.exit_code == 0
    assert "Windows sandbox preview" in result.output
    assert "experimental" in result.output
    assert "image" not in result.output


def test_setup_sandbox_installs_missing_bubblewrap_then_runs_smoke_doctor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []

    def fake_diagnose_sandbox(_cfg, *, include_smoke: bool):
        calls.append(("diagnose", include_smoke))
        return _ready_diagnostic() if include_smoke else _diagnostic()

    def fake_install_bubblewrap(*, plan):
        calls.append(("install", plan))
        return BubblewrapInstallResult(ok=True, command=plan.display, detail="installed")

    monkeypatch.setattr(cli_mod, "diagnose_sandbox", fake_diagnose_sandbox)
    monkeypatch.setattr(cli_mod, "detect_bubblewrap_install_plan", lambda: _PLAN)
    monkeypatch.setattr(cli_mod, "install_bubblewrap", fake_install_bubblewrap)

    result = CliRunner().invoke(alysis_app, ["setup", "sandbox"], env=_env(tmp_path))

    assert result.exit_code == 0, result.output
    assert calls == [("diagnose", False), ("install", _PLAN), ("diagnose", True)]
    assert "Installing bubblewrap" in result.output
    assert "Alysis Code sandbox is ready" in result.output


def test_setup_sandbox_reports_a_failed_bubblewrap_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli_mod, "diagnose_sandbox", lambda _cfg, *, include_smoke: _diagnostic())
    monkeypatch.setattr(cli_mod, "detect_bubblewrap_install_plan", lambda: _PLAN)
    monkeypatch.setattr(
        cli_mod,
        "install_bubblewrap",
        lambda *, plan: BubblewrapInstallResult(ok=False, command=plan.display, detail="exit 100"),
    )

    result = CliRunner().invoke(alysis_app, ["sandbox", "setup"], env=_env(tmp_path))

    assert result.exit_code == 1
    assert "Bubblewrap install did not complete" in result.output
    assert "exit 100" in result.output


def test_sandbox_setup_no_install_keeps_actionable_guidance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_diagnose_sandbox(_cfg, *, include_smoke: bool):
        assert include_smoke is False
        return _diagnostic()

    def unexpected_install(**_kwargs):
        raise AssertionError("--no-install must not run the package manager")

    monkeypatch.setattr(cli_mod, "diagnose_sandbox", fake_diagnose_sandbox)
    monkeypatch.setattr(cli_mod, "detect_bubblewrap_install_plan", lambda: _PLAN)
    monkeypatch.setattr(cli_mod, "install_bubblewrap", unexpected_install)

    result = CliRunner().invoke(
        alysis_app,
        ["sandbox", "setup", "--no-install"],
        env=_env(tmp_path),
    )

    assert result.exit_code == 1
    assert "Alysis Code needs a safe runner" in result.output
    assert "alysis setup sandbox" in result.output


def test_sandbox_pull_command_is_gone(tmp_path: Path) -> None:
    result = CliRunner().invoke(alysis_app, ["sandbox", "pull"], env=_env(tmp_path))
    assert result.exit_code != 0
