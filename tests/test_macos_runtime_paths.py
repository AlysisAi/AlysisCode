"""Language-independent discovery and private HOME projection."""

from __future__ import annotations

import json
import os
import shlex
import sys
import uuid
from fnmatch import fnmatchcase
from pathlib import Path

import pytest

from alysis_code.macos_sandbox import project_read_paths, runtime_read_paths
from alysis_code.posix_runtime_paths import path_runtime_paths
from alysis_code.sandbox_runner import SeatbeltShellRunner


def executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\nprintf runtime-ok\n")
    path.chmod(0o755)
    return path


def test_unknown_executables_aliases_and_code_dirs_without_adjacent_data(tmp_path):
    prefix = tmp_path / "installation"
    tool = executable(prefix / "bin" / ("工具-" + uuid.uuid4().hex))
    library = prefix / "lib"
    library.mkdir()
    alias = tmp_path / "launchers" / "alias"
    alias.parent.mkdir()
    alias.symlink_to(tool)
    secret = tool.parent / "private-config"
    secret.write_text("synthetic")
    (alias.parent / "subdirectory").mkdir()
    paths = runtime_read_paths(str(alias.parent) + os.pathsep + str(tool.parent))
    assert {tool, alias, library} <= set(paths)
    assert all(not secret.is_relative_to(p) for p in paths)
    assert alias.parent / "subdirectory" not in paths


def test_system_path_alias_discovers_external_installation(tmp_path, require_symlinks):
    system = tmp_path / "system"
    alias = system / "bin" / uuid.uuid4().hex
    alias.parent.mkdir(parents=True)
    tool = executable(tmp_path / "installation" / "bin" / alias.name)
    library = tool.parent.parent / "lib"
    library.mkdir()
    alias.symlink_to(tool)
    ordinary = executable(alias.parent / "already-mounted")
    paths = path_runtime_paths(str(alias.parent), system_paths=(system,))
    assert {tool, library} <= set(paths)
    assert alias not in paths and ordinary not in paths


def test_discovered_code_directory_includes_canonical_target(tmp_path, require_symlinks):
    tool = executable(tmp_path / "installation" / "bin" / uuid.uuid4().hex)
    target = tool.parent.parent / "lib-platform"
    target.mkdir()
    library = tool.parent.parent / "lib"
    library.symlink_to(target.name, target_is_directory=True)
    paths = path_runtime_paths(str(tool.parent))
    assert {tool, library, target} <= set(paths)


def test_system_path_directory_alias_discovers_regular_external_executables(
    tmp_path, require_symlinks
):
    system = tmp_path / "system"
    system.mkdir()
    tool = executable(tmp_path / "installation" / "bin" / uuid.uuid4().hex)
    (system / "bin").symlink_to(tool.parent, target_is_directory=True)
    paths = path_runtime_paths(str(system / "bin"), system_paths=(system,))
    assert tool in paths


def test_workspace_path_entries_cannot_promote_external_symlinks(tmp_path, monkeypatch):
    workspace = tmp_path / "project"
    workspace.mkdir()
    tool = executable(tmp_path / "host-install" / "bin" / uuid.uuid4().hex)
    (workspace / "alias").symlink_to(tool)
    outside_alias = tmp_path / "workspace-alias"
    outside_alias.symlink_to(workspace, target_is_directory=True)
    monkeypatch.chdir(workspace)
    paths = runtime_read_paths(
        os.pathsep.join(("", ".", "../host-install/bin", str(workspace), str(outside_alias))),
        workspace_roots=(workspace,),
    )
    assert all(not tool.is_relative_to(p.resolve()) for p in paths)


def test_unusable_path_entries_do_not_hide_other_installed_tools(tmp_path):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    missing = tmp_path / "missing"
    tool = executable(tmp_path / "installation" / "bin" / uuid.uuid4().hex)
    paths = runtime_read_paths(os.pathsep.join(map(str, (loop, missing, tool, tool.parent))))
    assert tool in paths
    assert loop not in paths
    assert missing not in paths


@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt required")
def test_unusable_path_entry_keeps_execution_contained(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    private = tmp_path / "private"
    private.write_text("synthetic")
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    monkeypatch.setenv("PATH", str(loop) + os.pathsep + os.defpath)
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    command = shlex.join(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            f"from pathlib import Path; Path({str(private)!r}).read_text()",
        ]
    )
    result = SeatbeltShellRunner().run(root=project, cwd=project, cmd=command, timeout_s=10)
    assert result.returncode != 0
    assert "PermissionError" in result.stderr
    assert private.read_text() == "synthetic"


def test_projection_does_not_write_through_links_or_replace_staged_files(tmp_path):
    user_home, scratch = tmp_path / "user", tmp_path / "scratch"
    scratch.mkdir()
    runtime = user_home / "custom" / "sdk"
    runtime.mkdir(parents=True)
    (runtime / "data").write_text("runtime")
    (user_home / "config").write_text("host")
    (scratch / "config").write_text("staged")
    project_read_paths(
        scratch,
        (runtime / "absent" / "child", runtime, user_home / "config", user_home / ".." / "escape"),
        user_home=user_home,
    )
    assert (scratch / "custom" / "sdk" / "data").read_text() == "runtime"
    assert (scratch / "config").read_text() == "staged"
    assert not (runtime / "absent").exists()
    assert not (tmp_path / "escape").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt required")
def test_home_relative_runtime_and_exact_file_grants_are_scoped(tmp_path, monkeypatch):
    user_home, project = tmp_path / "user", tmp_path / "project"
    project.mkdir()
    runtime = user_home / ".unknown-tool" / "sdk"
    runtime.mkdir(parents=True)
    (runtime / "data").write_text("runtime")
    config = runtime.parent / "approved-config"
    config.write_text("synthetic-approved")
    private = runtime.parent / "unapproved-config"
    private.write_text("synthetic-private")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: user_home))
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("ALYSIS_DESKTOP_CONTROL_PATHS", "[]")
    monkeypatch.setenv("ALYSIS_DESKTOP_RUNTIME_ROOTS", "[]")
    source = f"""import json,os
from pathlib import Path
home=Path.home()/'.unknown-tool'
out={{'runtime':os.access(home/'sdk/data',os.R_OK),
      'approved':os.access(home/'approved-config',os.R_OK),
      'private':os.access({str(private)!r},os.R_OK)}}
for key,path in [('sdk_write',home/'sdk/changed'),('cache_write',home/'cache/data')]:
 try: path.parent.mkdir(parents=True,exist_ok=True); path.write_text('new'); out[key]=True
 except PermissionError: out[key]=False
print(json.dumps(out))
"""
    cmd = shlex.join([sys.executable, "-I", "-B", "-c", source])
    for granted in (True, False):
        runner = SeatbeltShellRunner(
            additional_read_roots=(str(runtime),) if granted else (),
            additional_read_files=(str(config),) if granted else (),
        )
        result = runner.run(root=project, cwd=project, cmd=cmd, timeout_s=10)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout) == {
            "runtime": granted,
            "approved": granted,
            "private": False,
            "sdk_write": not granted,
            "cache_write": True,
        }
    assert not (runtime / "changed").exists()
    assert not (runtime.parent / "cache").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="native Seatbelt required")
def test_workspace_executable_alias_cannot_read_host_target(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    tool = executable(tmp_path / "host" / "bin" / uuid.uuid4().hex)
    (project / "host-tool").symlink_to(tool)
    monkeypatch.setenv("PATH", str(project) + os.pathsep + os.defpath)
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    result = SeatbeltShellRunner().run(root=project, cwd=project, cmd="host-tool", timeout_s=10)
    assert result.returncode != 0
    assert "runtime-ok" not in result.stdout


def test_homebrew_openssl_configuration_does_not_grant_adjacent_settings(monkeypatch):
    original_exists, original_glob = Path.exists, Path.glob
    etc = [Path("/usr/local/etc"), Path("/opt/homebrew/etc")]
    versions = ("openssl@1.1", "openssl@3", "openssl@4", "openssl@12")
    configurations = {
        folder / version / name
        for folder in etc
        for version in versions
        for name in ("openssl.cnf", "cert.pem")
    }
    others = {
        folder / name
        for folder in etc
        for name in ("openssl@4/private", "openssl@4/openssl.cnf.dist", "openssl@x/openssl.cnf")
        + ("openssl/openssl.cnf", "my.cnf")
    }
    monkeypatch.setattr(
        Path, "exists", lambda path: path in configurations | others or original_exists(path)
    )

    def glob(path, pattern):
        if path not in etc:
            return original_glob(path, pattern)
        names = (*versions, "openssl@x", "openssl", "my.cnf")
        return (path / name for name in names if fnmatchcase(name, pattern))

    monkeypatch.setattr(Path, "glob", glob)
    paths = runtime_read_paths("")
    assert configurations <= set(paths)
    for private in (*others, *(config.parent for config in configurations)):
        assert not any(private.is_relative_to(path) for path in paths)


def test_the_gems_of_the_macs_own_ruby_are_readable_and_not_their_neighbours(monkeypatch):
    original = Path.exists
    neighbours = {Path("/Library") / name for name in ("Preferences", "Keychains", "Caches")}
    shown = neighbours | {Path("/Library"), Path("/Library/Ruby")}
    monkeypatch.setattr(Path, "exists", lambda path: path in shown or original(path))
    paths = runtime_read_paths("")
    assert Path("/Library/Ruby") in paths
    assert not any(place.is_relative_to(path) for place in neighbours for path in paths)


@pytest.mark.skipif(
    sys.platform != "darwin" or not os.path.exists("/usr/bin/ruby"), reason="macOS' Ruby required"
)
def test_the_macs_own_ruby_starts_with_its_gems(tmp_path, monkeypatch):
    project = tmp_path / "έργο"
    project.mkdir()
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", str(tmp_path / "data"))
    for command in ("/usr/bin/ruby -e 'puts Gem::VERSION'", "/usr/bin/gem list --local"):
        result = SeatbeltShellRunner().run(root=project, cwd=project, cmd=command, timeout_s=60)
        assert result.returncode == 0 and result.stdout.strip(), result.stderr


@pytest.mark.parametrize("roots", [(), ("/opt/node",), ("/",), ("/home/épreuve/λ", "/usr")])
def test_below_any_answers_like_is_relative_to(roots):
    from alysis_code.posix_runtime_paths import below_any

    roots = tuple(map(Path, roots))
    below = below_any(roots)
    for name in ("/", "/opt", "/opt/node", "/opt/node22/bin", "/opt/node/bin", "/usr/lib"):
        path = Path(name)
        assert below(path) is any(path.is_relative_to(root) for root in roots), name
    for name in ("/home/épreuve", "/home/épreuve/λ/bin", "/home/épreuve/λx"):
        path = Path(name)
        assert below(path) is any(path.is_relative_to(root) for root in roots), name
