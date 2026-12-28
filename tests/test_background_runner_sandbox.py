from __future__ import annotations

import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import alysis_code.background_runner as background_runner_mod
import alysis_code.sandbox_runner as sandbox_runner_mod
from alysis_code.background_runner import (
    BwrapBackgroundRunner,
    DisabledBackgroundRunner,
    HostBackgroundRunner,
    build_background_shell_runner,
)
from alysis_code.config import AppConfig, ConfigError
from alysis_code.process_basics import apply_command_defaults


@pytest.fixture(autouse=True)
def _disable_real_bwrap_cgroup_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(background_runner_mod, "_supports_bwrap_unshare_cgroup", lambda: False)


class FakePopen:
    def __init__(self, *args: object, **kwargs: object) -> None:
        self.args = args
        self.kwargs = kwargs
        self.pid = 12345
        self.stdout = None
        self.stderr = None
        self.returncode = None

    def poll(self) -> int | None:
        return self.returncode


def _cfg(
    *,
    mode: str = "off",
    backend: str = "auto",
    network: str = "off",
    clear_env: bool = False,
    protect_repo_meta: bool = False,
) -> AppConfig:
    cfg = AppConfig(model="test-model")
    cfg.extra_fields = {
        "shell_sandbox": {
            "mode": mode,
            "backend": backend,
            "network": network,
            "clear_env": clear_env,
            "protect_repo_meta": protect_repo_meta,
        }
    }
    return cfg


def _plain_cfg() -> AppConfig:
    cfg = AppConfig(model="test-model")
    cfg.extra_fields = {}
    return cfg


def _patch_popen(monkeypatch: pytest.MonkeyPatch, calls: list[dict[str, object]]) -> None:
    def fake_popen(*args: object, **kwargs: object) -> FakePopen:
        calls.append({"args": args, "kwargs": kwargs})
        return FakePopen(*args, **kwargs)

    monkeypatch.setattr(background_runner_mod.subprocess, "Popen", fake_popen)


def _argv_from_call(call: dict[str, object]) -> list[str]:
    args = call["args"]
    assert isinstance(args, tuple)
    return list(args[0])  # type: ignore[arg-type]


def _kwargs_from_call(call: dict[str, object]) -> dict[str, object]:
    kwargs = call["kwargs"]
    assert isinstance(kwargs, dict)
    return kwargs


def test_bwrap_background_runner_uses_extracted_argv_helper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[dict[str, object]] = []
    _patch_popen(monkeypatch, calls)
    monkeypatch.setattr(
        background_runner_mod,
        "_build_bwrap_argv",
        lambda **_kwargs: (["bwrap", "sentinel"], {"BASE": "1"}),
    )

    spawn = BwrapBackgroundRunner().start(root=tmp_path, cwd=tmp_path, cmd="echo hi")

    assert _argv_from_call(calls[0]) == ["bwrap", "sentinel"]
    assert _kwargs_from_call(calls[0])["env"] == apply_command_defaults({"BASE": "1"})
    assert spawn.started_argv == ("bwrap", "sentinel")


def test_bwrap_background_runner_uses_devnull_pipe_pipe_streams(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    if os.name == "nt":
        pytest.skip("bwrap background runner is Linux-only at the factory boundary")
    calls: list[dict[str, object]] = []
    _patch_popen(monkeypatch, calls)
    monkeypatch.setattr(
        background_runner_mod,
        "_build_bwrap_argv",
        lambda **_kwargs: (["bwrap", "sentinel"], {}),
    )

    BwrapBackgroundRunner().start(root=tmp_path, cwd=tmp_path, cmd="echo hi")

    kwargs = _kwargs_from_call(calls[0])
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert kwargs["stdout"] is subprocess.PIPE
    assert kwargs["stderr"] is subprocess.PIPE
    assert kwargs["bufsize"] == 0
    assert kwargs["start_new_session"] is True


def test_bwrap_background_runner_filters_sensitive_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[dict[str, object]] = []
    _patch_popen(monkeypatch, calls)
    monkeypatch.setattr(
        background_runner_mod,
        "_build_bwrap_argv",
        lambda **_kwargs: (["bwrap", "sentinel"], {"BASE": "1"}),
    )

    BwrapBackgroundRunner().start(
        root=tmp_path,
        cwd=tmp_path,
        cmd="echo hi",
        env_overrides={"ALYSIS_API_KEY": "x", "SAFE": "y"},
    )

    env = _kwargs_from_call(calls[0])["env"]
    assert isinstance(env, dict)
    assert "ALYSIS_API_KEY" not in env
    assert env["SAFE"] == "y"
    assert env["BASE"] == "1"


def test_bwrap_background_runner_cleanup_leaves_nothing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[dict[str, object]] = []
    _patch_popen(monkeypatch, calls)
    monkeypatch.setattr(
        background_runner_mod,
        "_build_bwrap_argv",
        lambda **_kwargs: (["bwrap", "sentinel"], {}),
    )

    spawn = BwrapBackgroundRunner().start(root=tmp_path, cwd=tmp_path, cmd="echo hi")

    spawn.cleanup()
    spawn.cleanup()
    assert not list(tmp_path.iterdir())


def test_bwrap_background_runner_uses_process_group_termination(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[dict[str, object]] = []
    _patch_popen(monkeypatch, calls)
    monkeypatch.setattr(
        background_runner_mod,
        "_build_bwrap_argv",
        lambda **_kwargs: (["bwrap", "sentinel"], {}),
    )

    spawn = BwrapBackgroundRunner().start(root=tmp_path, cwd=tmp_path, cmd="echo hi")

    assert spawn.termination_mode == "process_group"


def test_bwrap_background_runner_resolves_cgroup_support_outside_argv_helper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[dict[str, object]] = []
    helper_calls: list[dict[str, object]] = []
    _patch_popen(monkeypatch, calls)
    monkeypatch.setattr(background_runner_mod, "_supports_bwrap_unshare_cgroup", lambda: True)

    def fake_build_bwrap_argv(**kwargs: object) -> tuple[list[str], dict[str, str]]:
        helper_calls.append(kwargs)
        return ["bwrap", "sentinel"], {}

    monkeypatch.setattr(background_runner_mod, "_build_bwrap_argv", fake_build_bwrap_argv)

    BwrapBackgroundRunner().start(root=tmp_path, cwd=tmp_path, cmd="echo hi")

    assert helper_calls[0]["unshare_cgroup"] is True


def test_build_background_shell_runner_off_mode_returns_host_runner(tmp_path: Path) -> None:
    runner = build_background_shell_runner(_cfg(mode="off", backend="auto"), tmp_path)
    assert isinstance(runner, HostBackgroundRunner)


def test_build_background_shell_runner_default_strict_mode_errors_when_no_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_runner_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_runner_mod.shutil, "which", lambda _name: None)

    with pytest.raises(ConfigError, match="background processes"):
        build_background_shell_runner(_plain_cfg(), tmp_path)


def test_build_background_shell_runner_warn_mode_returns_disabled_when_no_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warnings: list[str] = []
    monkeypatch.setattr(sandbox_runner_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_runner_mod.shutil, "which", lambda _name: None)

    runner = build_background_shell_runner(
        _cfg(mode="warn", backend="auto"),
        tmp_path,
        warning_callback=warnings.append,
    )

    assert isinstance(runner, DisabledBackgroundRunner)
    assert "host fallback is disabled" in runner.reason
    assert len(warnings) == 1


def test_build_background_shell_runner_auto_prefers_bwrap_on_linux(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_runner_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        sandbox_runner_mod.shutil,
        "which",
        lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
    )

    runner = build_background_shell_runner(_plain_cfg(), tmp_path)

    assert isinstance(runner, BwrapBackgroundRunner)


def test_build_background_shell_runner_auto_never_falls_back_to_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_runner_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        sandbox_runner_mod.shutil,
        "which",
        lambda name: "/usr/bin/docker" if name == "docker" else None,
    )

    with pytest.raises(ConfigError, match="background processes"):
        build_background_shell_runner(_plain_cfg(), tmp_path)


def test_build_background_shell_runner_explicit_bwrap_errors_when_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sandbox_runner_mod.platform, "system", lambda: "Linux")
    monkeypatch.setattr(sandbox_runner_mod.shutil, "which", lambda _name: None)

    with pytest.raises(ConfigError, match="bwrap backend selected"):
        build_background_shell_runner(_cfg(mode="strict", backend="bwrap"), tmp_path)


def test_build_background_shell_runner_rejects_removed_docker_backend(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Docker sandbox was removed"):
        build_background_shell_runner(_cfg(mode="strict", backend="docker"), tmp_path)


def test_build_bwrap_argv_matches_inline_construction(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("PATH", os.defpath)
    monkeypatch.setattr(
        sandbox_runner_mod.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("_build_bwrap_argv must not call subprocess.run"),
    )
    monkeypatch.setattr(sandbox_runner_mod.shutil, "which", lambda *_args, **_kwargs: None)

    first_argv, first_env = sandbox_runner_mod._build_bwrap_argv(
        root=tmp_path,
        cwd=tmp_path,
        cmd="echo hi",
        network="off",
        clear_env=False,
        profile="hardened",
        unshare_cgroup=False,
    )
    second_argv, second_env = sandbox_runner_mod._build_bwrap_argv(
        root=tmp_path,
        cwd=tmp_path,
        cmd="echo hi",
        network="off",
        clear_env=False,
        profile="hardened",
        unshare_cgroup=False,
    )

    assert second_argv == first_argv
    assert second_env == first_env
    assert first_argv[-3:] == ["sh", "-lc", "echo hi"]


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or shutil.which("bwrap") is None,
    reason="needs Bubblewrap",
)
def test_a_sandboxed_program_goes_on_after_the_thread_of_its_turn(tmp_path: Path) -> None:
    spawns = []

    def turn() -> None:
        spawns.append(
            BwrapBackgroundRunner().start(root=tmp_path, cwd=tmp_path, cmd="echo έτοιμο; sleep 60")
        )
        # The sandbox is up, and with it the wish to end with its parent.
        assert spawns[0].popen.stdout.readline().decode() == "έτοιμο\n"

    thread = threading.Thread(target=turn)
    thread.start()
    thread.join()
    spawn = spawns[0]
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            spawn.popen.wait(timeout=1)
    finally:
        spawn.popen.kill()
        spawn.popen.communicate()
        spawn.cleanup()
