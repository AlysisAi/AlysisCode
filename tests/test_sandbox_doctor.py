from __future__ import annotations

import subprocess

import pytest

import alysis_code.sandbox_doctor as sandbox_doctor_mod
from alysis_code.config import AppConfig
from alysis_code.sandbox_doctor import diagnose_sandbox


def _cfg(*, mode: str = "strict", backend: str = "auto") -> AppConfig:
    cfg = AppConfig(model="test-model")
    cfg.extra_fields = {
        "shell_sandbox": {
            "mode": mode,
            "backend": backend,
        }
    }
    return cfg


def _cp(args: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(
        args=args,
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def test_diagnose_sandbox_no_backend_gives_beginner_next_steps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_doctor_mod.shutil, "which", lambda _name: None)

    result = diagnose_sandbox(_cfg(), include_smoke=False)

    assert result.ready is False
    assert result.selected_backend is None
    assert "Install Bubblewrap" in result.next_steps[0]
    assert "alysis setup sandbox" in result.next_steps[0]
    assert "ALYSIS_SHELL_SANDBOX_FALLBACK=ask" in result.next_steps[1]


def test_diagnose_sandbox_auto_ignores_docker_on_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        sandbox_doctor_mod.shutil,
        "which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )
    monkeypatch.setattr(
        sandbox_doctor_mod.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("the doctor must not run Docker"),
    )

    result = diagnose_sandbox(_cfg(), include_smoke=True)

    assert result.ready is False
    assert result.selected_backend is None
    assert not any("docker" in check.name.lower() for check in result.checks)
    assert not any("docker" in step.lower() for step in result.next_steps)


def test_diagnose_sandbox_bwrap_ready_after_smoke(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        sandbox_doctor_mod.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )

    def fake_smoke(*, checks, settings):  # type: ignore[no-untyped-def]
        checks.append(sandbox_doctor_mod.SandboxCheck("sandbox smoke test", "ok", "ran"))

    monkeypatch.setattr(sandbox_doctor_mod, "_append_smoke_check", fake_smoke)

    result = diagnose_sandbox(_cfg(), include_smoke=True)

    assert result.ready is True
    assert result.selected_backend == "bwrap"
    assert result.next_steps == ("Sandbox is ready.",)


def test_diagnose_sandbox_explicit_bwrap_reports_linux_only_on_other_platforms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sandbox_doctor_mod.shutil, "which", lambda _name: None)

    result = diagnose_sandbox(_cfg(backend="bwrap"), include_smoke=False)

    assert result.ready is False
    assert result.selected_backend == "bwrap"
    bubblewrap = next(check for check in result.checks if check.name == "bubblewrap")
    assert bubblewrap.status == "skipped"
    assert "only supported on Linux" in bubblewrap.detail
    assert "shell_sandbox.backend to auto" in result.next_steps[0]


def test_diagnose_sandbox_mode_off_is_reported_as_disabled() -> None:
    result = diagnose_sandbox(_cfg(mode="off"), include_smoke=True)

    assert result.ready is True
    assert result.status == "disabled"
    assert result.selected_backend is None
    assert result.checks[0].status == "disabled"


def test_detect_bubblewrap_install_plan_apt_with_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_doctor_mod, "_needs_sudo", lambda: True)
    available = {"apt-get": "/usr/bin/apt-get", "sudo": "/usr/bin/sudo"}
    monkeypatch.setattr(sandbox_doctor_mod.shutil, "which", lambda name: available.get(name))

    plan = sandbox_doctor_mod.detect_bubblewrap_install_plan()

    assert plan is not None
    assert plan.manager == "apt-get"
    assert plan.refresh_command == ("sudo", "apt-get", "update")
    assert plan.command == ("sudo", "apt-get", "install", "-y", "bubblewrap")
    assert plan.display == "sudo apt-get update && sudo apt-get install -y bubblewrap"


def test_detect_bubblewrap_install_plan_root_drops_sudo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_doctor_mod, "_needs_sudo", lambda: False)
    monkeypatch.setattr(
        sandbox_doctor_mod.shutil,
        "which",
        lambda name: "/sbin/apk" if name == "apk" else None,
    )

    plan = sandbox_doctor_mod.detect_bubblewrap_install_plan()

    assert plan is not None
    assert plan.command == ("apk", "add", "bubblewrap")
    assert plan.refresh_command is None
    assert plan.display == "apk add bubblewrap"


def test_detect_bubblewrap_install_plan_apt_as_root_refreshes_without_sudo(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_doctor_mod, "_needs_sudo", lambda: False)
    monkeypatch.setattr(
        sandbox_doctor_mod.shutil,
        "which",
        lambda name: "/usr/bin/apt-get" if name == "apt-get" else None,
    )

    plan = sandbox_doctor_mod.detect_bubblewrap_install_plan()

    assert plan is not None
    assert plan.refresh_command == ("apt-get", "update")
    assert plan.command == ("apt-get", "install", "-y", "bubblewrap")


def test_detect_bubblewrap_install_plan_none_when_already_installed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        sandbox_doctor_mod.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )

    assert sandbox_doctor_mod.detect_bubblewrap_install_plan() is None


def test_detect_bubblewrap_install_plan_none_on_non_linux(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(sandbox_doctor_mod.shutil, "which", lambda _name: None)

    assert sandbox_doctor_mod.detect_bubblewrap_install_plan() is None


def test_detect_bubblewrap_install_plan_none_when_sudo_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_doctor_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_doctor_mod, "_needs_sudo", lambda: True)
    monkeypatch.setattr(
        sandbox_doctor_mod.shutil,
        "which",
        lambda name: "/usr/bin/apt-get" if name == "apt-get" else None,
    )

    assert sandbox_doctor_mod.detect_bubblewrap_install_plan() is None


def test_install_bubblewrap_success(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = sandbox_doctor_mod.BubblewrapInstallPlan(
        manager="apt-get",
        command=("apt-get", "install", "-y", "bubblewrap"),
        display="apt-get install -y bubblewrap",
    )
    ran: list[list[str]] = []

    def fake_run(args, **_kwargs):  # type: ignore[no-untyped-def]
        ran.append(list(args))
        return _cp(args, returncode=0)

    monkeypatch.setattr(sandbox_doctor_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sandbox_doctor_mod.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )

    result = sandbox_doctor_mod.install_bubblewrap(plan=plan)

    assert result.ok is True
    assert ran == [["apt-get", "install", "-y", "bubblewrap"]]


def test_install_bubblewrap_reports_when_binary_still_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan = sandbox_doctor_mod.BubblewrapInstallPlan(
        manager="apt-get",
        command=("apt-get", "install", "-y", "bubblewrap"),
        display="apt-get install -y bubblewrap",
    )
    monkeypatch.setattr(
        sandbox_doctor_mod.subprocess, "run", lambda args, **_kwargs: _cp(args, returncode=0)
    )
    monkeypatch.setattr(sandbox_doctor_mod.shutil, "which", lambda _name: None)

    result = sandbox_doctor_mod.install_bubblewrap(plan=plan)

    assert result.ok is False
    assert "still not on PATH" in result.detail


def test_install_bubblewrap_reports_nonzero_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    plan = sandbox_doctor_mod.BubblewrapInstallPlan(
        manager="apt-get",
        command=("apt-get", "install", "-y", "bubblewrap"),
        display="apt-get install -y bubblewrap",
    )
    monkeypatch.setattr(
        sandbox_doctor_mod.subprocess, "run", lambda args, **_kwargs: _cp(args, returncode=100)
    )

    result = sandbox_doctor_mod.install_bubblewrap(plan=plan)

    assert result.ok is False
    assert "code 100" in result.detail


def _apt_plan_with_refresh() -> sandbox_doctor_mod.BubblewrapInstallPlan:
    return sandbox_doctor_mod.BubblewrapInstallPlan(
        manager="apt-get",
        command=("sudo", "apt-get", "install", "-y", "bubblewrap"),
        display="sudo apt-get update && sudo apt-get install -y bubblewrap",
        refresh_command=("sudo", "apt-get", "update"),
    )


def test_install_bubblewrap_refreshes_package_index_before_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[list[str]] = []

    def fake_run(args, **_kwargs):  # type: ignore[no-untyped-def]
        ran.append(list(args))
        return _cp(args, returncode=0)

    monkeypatch.setattr(sandbox_doctor_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sandbox_doctor_mod.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )

    result = sandbox_doctor_mod.install_bubblewrap(plan=_apt_plan_with_refresh())

    assert result.ok is True
    assert ran == [
        ["sudo", "apt-get", "update"],
        ["sudo", "apt-get", "install", "-y", "bubblewrap"],
    ]


def test_install_bubblewrap_continues_after_partial_apt_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # One broken third-party repository makes `apt-get update` exit 100; the
    # distro archive still serves bubblewrap, so the install must still run.
    ran: list[list[str]] = []

    def fake_run(args, **_kwargs):  # type: ignore[no-untyped-def]
        ran.append(list(args))
        return _cp(args, returncode=100 if "update" in args else 0)

    monkeypatch.setattr(sandbox_doctor_mod.subprocess, "run", fake_run)
    monkeypatch.setattr(
        sandbox_doctor_mod.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )

    result = sandbox_doctor_mod.install_bubblewrap(plan=_apt_plan_with_refresh())

    assert result.ok is True
    assert ran[-1] == ["sudo", "apt-get", "install", "-y", "bubblewrap"]


def test_install_bubblewrap_failure_mentions_partial_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        sandbox_doctor_mod.subprocess,
        "run",
        lambda args, **_kwargs: _cp(args, returncode=100),
    )

    result = sandbox_doctor_mod.install_bubblewrap(plan=_apt_plan_with_refresh())

    assert result.ok is False
    assert "package manager exited with code 100" in result.detail
    assert "refresh also reported errors" in result.detail


def test_install_bubblewrap_stops_when_refresh_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # sudo exits 1 on a rejected password; running the install next would only
    # prompt for the password a second time.
    ran: list[list[str]] = []

    def fake_run(args, **_kwargs):  # type: ignore[no-untyped-def]
        ran.append(list(args))
        return _cp(args, returncode=1)

    monkeypatch.setattr(sandbox_doctor_mod.subprocess, "run", fake_run)

    result = sandbox_doctor_mod.install_bubblewrap(plan=_apt_plan_with_refresh())

    assert result.ok is False
    assert ran == [["sudo", "apt-get", "update"]]
    assert "package index refresh exited with code 1" in result.detail


def test_install_bubblewrap_refresh_timeout_stops_install(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ran: list[list[str]] = []

    def fake_run(args, **kwargs):  # type: ignore[no-untyped-def]
        ran.append(list(args))
        raise subprocess.TimeoutExpired(cmd=args, timeout=kwargs["timeout"])

    monkeypatch.setattr(sandbox_doctor_mod.subprocess, "run", fake_run)

    result = sandbox_doctor_mod.install_bubblewrap(plan=_apt_plan_with_refresh(), timeout_s=7)

    assert result.ok is False
    assert ran == [["sudo", "apt-get", "update"]]
    assert "refresh timed out after 7s" in result.detail


def test_install_bubblewrap_without_plan_when_unsupported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_doctor_mod, "detect_bubblewrap_install_plan", lambda: None)

    result = sandbox_doctor_mod.install_bubblewrap()

    assert result.ok is False
    assert "No supported Linux package manager" in result.detail
