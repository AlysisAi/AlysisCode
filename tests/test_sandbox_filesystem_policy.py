"""The filesystem ceiling must survive runner selection and every mount path."""

from __future__ import annotations

import os

import pytest

import alysis_code.background_runner as background
import alysis_code.sandbox_runner as sandbox
from alysis_code.config import ConfigError
from alysis_code.sandbox_settings import ShellSandboxSettings


@pytest.fixture(autouse=True)
def no_platform_probes(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", os.defpath)
    monkeypatch.setattr(sandbox, "ensure_minimal_etc_dir", lambda **_: tmp_path)
    monkeypatch.setattr(sandbox, "_supports_bwrap_unshare_cgroup", lambda: False)
    monkeypatch.setattr(background, "_supports_bwrap_unshare_cgroup", lambda: False)


def bwrap_args(root, *, filesystem_access="read-only", **overrides):
    kwargs = dict(
        root=root,
        cwd=root,
        cmd="git add .",
        network="off",
        clear_env=True,
        profile="hardened",
        unshare_cgroup=False,
        filesystem_access=filesystem_access,
    )
    kwargs.update(overrides)
    return sandbox._build_bwrap_argv(**kwargs)[0]


@pytest.mark.parametrize("profile", ["compat", "hardened"])
@pytest.mark.parametrize("safe_git_exception", [False, True])
def test_bwrap_readonly_covers_safe_git_and_alternate_runtime_mounts(
    tmp_path,
    monkeypatch,
    profile,
    safe_git_exception,
):
    root = tmp_path / "workspace"
    root.mkdir()
    (root / ".git").mkdir()
    # The engine Python runtime can also be mounted at its original host path.
    monkeypatch.setattr(sandbox, "_python_runtime_ro_bind_roots", lambda: (tmp_path,))
    args = bwrap_args(root, profile=profile, allow_repo_meta_writes=safe_git_exception)
    assert ["--ro-bind", os.fspath(root), "/workspace"] == args[
        args.index("/workspace") - 2 : args.index("/workspace") + 1
    ]
    assert "--bind" not in args
    assert "--bind-try" not in args
    assert os.fspath(tmp_path) in args


def test_readonly_rejects_cwd_outside_workspace(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    with pytest.raises(RuntimeError, match="outside"):
        bwrap_args(root, cwd=tmp_path)


def test_unknown_filesystem_policy_is_rejected(tmp_path):
    with pytest.raises(ConfigError, match="filesystem policy"):
        bwrap_args(tmp_path, filesystem_access="typo")


def test_workspace_write_keeps_existing_mount_contract(tmp_path):
    args = bwrap_args(tmp_path, filesystem_access="workspace-write")
    assert args[args.index("--bind") + 1 : args.index("--bind") + 3] == [
        str(tmp_path),
        "/workspace",
    ]


def test_each_protected_metadata_folder_is_mounted_read_only_once(tmp_path):
    names = [".alysis", ".alysis_images", ".git", "alysis-feedback"]
    for name in names:
        (tmp_path / name).mkdir()

    args = bwrap_args(tmp_path, filesystem_access="workspace-write", cmd="true")
    protected = [
        args[index + 2]
        for index, arg in enumerate(args)
        if arg == "--ro-bind" and args[index + 2].startswith("/workspace/")
    ]
    assert sorted(protected) == [f"/workspace/{name}" for name in names]


@pytest.mark.parametrize(
    "backend,available", [("auto", True), ("seatbelt", True), ("seatbelt", False)]
)
def test_readonly_seatbelt_never_falls_back_to_host(backend, available):
    settings = ShellSandboxSettings(
        backend=backend, filesystem_access="read-only", unavailable_fallback="ask"
    )
    choice = sandbox.select_shell_sandbox_backend(
        settings, system="Darwin", which=lambda _: None, path_exists=lambda _: available
    )
    assert choice.backend == ("seatbelt" if available else None)
    assert not choice.requires_command_approval


@pytest.mark.parametrize("backend", ["bwrap"])
def test_factories_and_closed_stdin_keep_filesystem_ceiling(tmp_path, monkeypatch, backend):
    monkeypatch.setattr(sandbox.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox.shutil, "which", lambda name, **_: f"/usr/bin/{name}")
    settings = ShellSandboxSettings(backend=backend, filesystem_access="read-only")
    foreground = sandbox.build_shell_runner_from_settings(settings, tmp_path)
    verification = sandbox.with_closed_stdin(foreground)
    worker = background.build_background_shell_runner_from_settings(settings, tmp_path)
    assert (
        foreground.filesystem_access
        == verification.filesystem_access
        == worker.filesystem_access
        == "read-only"
    )
    assert verification.close_stdin is True


@pytest.mark.parametrize("execution", ["foreground", "background"])
@pytest.mark.parametrize("backend", ["bwrap"])
def test_runner_passes_filesystem_ceiling_to_mount_builder(
    tmp_path,
    monkeypatch,
    backend,
    execution,
):
    module = sandbox if execution == "foreground" else background
    runner_type = getattr(
        module, f"{backend.title()}{'Shell' if execution == 'foreground' else 'Background'}Runner"
    )

    class CapturedLaunch(Exception):
        pass

    def capture(**kwargs):
        assert kwargs["filesystem_access"] == "read-only"
        raise CapturedLaunch

    monkeypatch.setattr(module, f"_build_{backend}_argv", capture)
    runner = runner_type(filesystem_access="read-only")
    with pytest.raises(CapturedLaunch):
        if execution == "foreground":
            runner.run(root=tmp_path, cwd=tmp_path, cmd="git add .", timeout_s=1)
        else:
            runner.start(root=tmp_path, cwd=tmp_path, cmd="watch-command")
