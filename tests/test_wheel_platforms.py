"""The build hook splits Windows-only package data into the Windows wheel, never builds one."""

from __future__ import annotations

import json
import os
import tomllib
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from zipfile import ZipFile

import pytest
from hatchling.builders.sdist import SdistBuilder
from hatchling.builders.wheel import WheelBuilder

from alysis_code.wheel_platforms import (
    WHEEL_PLATFORM_ENVIRONMENT,
    WINDOWS_ONLY_ASSET_DIRECTORIES,
    WINDOWS_WHEEL_TAG,
)

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "src/alysis_code/assets"
ONE_FILE_MODULES = {"alysis_code/one_file_modules.bin", "alysis_code/one_file_engine.bin"}


def _hook_module():
    spec = spec_from_file_location("_test_alysis_hatch_build", ROOT / "hatch_build.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _initialize(builder_type, tmp_path: Path) -> dict:
    builder = builder_type(str(ROOT))
    hooks = builder.get_build_hooks(str(tmp_path))
    build_data = builder.get_default_build_data()
    hooks["custom"].initialize("standard", build_data)
    return build_data


def _windows_files() -> set[str]:
    return {
        f"alysis_code/assets/{path.relative_to(ASSETS).as_posix()}"
        for directory in WINDOWS_ONLY_ASSET_DIRECTORIES
        for path in (ASSETS / directory).rglob("*")
        if path.is_file()
    }


def test_wheel_target_excludes_exactly_the_windows_only_folders() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    exclude = project["tool"]["hatch"]["build"]["targets"]["wheel"]["exclude"]
    windows = {item for item in exclude if item.startswith("/src/alysis_code/assets/")}
    assert windows == {
        f"/src/alysis_code/assets/{directory}" for directory in WINDOWS_ONLY_ASSET_DIRECTORIES
    }
    # The sdist keeps every file: the Windows wheel is built from it.
    assert "/src/alysis_code" in project["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    assert all((ASSETS / directory).is_dir() for directory in WINDOWS_ONLY_ASSET_DIRECTORIES)


@pytest.mark.parametrize("platform", ["", "all", "windows"])
def test_default_and_windows_wheels_carry_every_windows_file(
    platform: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(WHEEL_PLATFORM_ENVIRONMENT, platform)
    monkeypatch.delenv("ALYSIS_LOCAL_CANDIDATE", raising=False)
    build_data = _initialize(WheelBuilder, tmp_path)

    forced = build_data["force_include"]
    assert set(forced.values()) == _windows_files() | ONE_FILE_MODULES
    # The files with modules are temporary ones of the build hook, gone with it.
    assert all(
        Path(source).is_file() for source in forced if forced[source] not in ONE_FILE_MODULES
    )
    if platform == "windows":
        assert build_data["tag"] == WINDOWS_WHEEL_TAG
        assert build_data["pure_python"] is False
    else:
        assert "tag" not in build_data


def test_portable_wheel_carries_no_windows_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(WHEEL_PLATFORM_ENVIRONMENT, "portable")
    monkeypatch.delenv("ALYSIS_LOCAL_CANDIDATE", raising=False)
    build_data = _initialize(WheelBuilder, tmp_path)

    assert set(build_data["force_include"].values()) == ONE_FILE_MODULES
    assert "tag" not in build_data


def test_sdist_keeps_its_own_complete_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(WHEEL_PLATFORM_ENVIRONMENT, "portable")
    monkeypatch.delenv("ALYSIS_LOCAL_CANDIDATE", raising=False)
    builder = SdistBuilder(str(ROOT))
    assert (
        _initialize(SdistBuilder, tmp_path)["force_include"]
        == builder.get_default_build_data()["force_include"]
    )


@pytest.mark.parametrize("value", ["mac", "Windows", "linux"])
def test_unknown_wheel_platform_refuses(
    value: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(WHEEL_PLATFORM_ENVIRONMENT, value)
    with pytest.raises(ValueError, match="must be one of all, portable, windows"):
        _initialize(WheelBuilder, tmp_path)


def test_local_candidates_refuse_a_split_wheel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(WHEEL_PLATFORM_ENVIRONMENT, "portable")
    monkeypatch.setenv("ALYSIS_LOCAL_CANDIDATE", "1")
    with pytest.raises(ValueError, match="Local candidates carry every platform"):
        _initialize(WheelBuilder, tmp_path)


def _asset_tree(root: Path) -> tuple[Path, dict[str, str]]:
    assets = root / "src/alysis_code/assets"
    git = assets / "windows-git"
    (git / "cmd").mkdir(parents=True)
    (git / "cmd/git.exe").write_bytes(b"MZ git")
    (git / "bundle-manifest.json").write_text(
        json.dumps({"files": {"cmd/git.exe": "0" * 64}}), encoding="utf-8"
    )
    bundle = {"alysis-sandbox.exe": "1" * 64, "manifest.json": "2" * 64}
    (assets / "windows-mxc").mkdir()
    for name in bundle:
        (assets / "windows-mxc" / name).write_bytes(name.encode())
    (assets / "git-sign").mkdir()
    (assets / "git-sign/alysis-git-ssh-sign.exe").write_bytes(b"MZ sign")
    return assets, bundle


def test_asset_files_map_every_inventoried_file(tmp_path: Path) -> None:
    _, bundle = _asset_tree(tmp_path)
    forced = _hook_module().windows_asset_files(tmp_path, WINDOWS_ONLY_ASSET_DIRECTORIES, bundle)
    assert sorted(forced.values()) == [
        "alysis_code/assets/git-sign/alysis-git-ssh-sign.exe",
        "alysis_code/assets/windows-git/bundle-manifest.json",
        "alysis_code/assets/windows-git/cmd/git.exe",
        "alysis_code/assets/windows-mxc/alysis-sandbox.exe",
        "alysis_code/assets/windows-mxc/manifest.json",
    ]


@pytest.mark.parametrize(
    "stray",
    [
        "windows-git/cmd/untracked.dll",
        "windows-mxc/debug.log",
    ],
)
def test_asset_files_refuse_files_outside_their_inventory(tmp_path: Path, stray: str) -> None:
    assets, bundle = _asset_tree(tmp_path)
    (assets / stray).write_bytes(b"stray")
    with pytest.raises(ValueError, match="does not match its inventory"):
        _hook_module().windows_asset_files(tmp_path, WINDOWS_ONLY_ASSET_DIRECTORIES, bundle)


def test_asset_files_refuse_missing_inventoried_files(tmp_path: Path) -> None:
    assets, bundle = _asset_tree(tmp_path)
    (assets / "windows-mxc/manifest.json").unlink()
    with pytest.raises(ValueError, match="does not match its inventory"):
        _hook_module().windows_asset_files(tmp_path, WINDOWS_ONLY_ASSET_DIRECTORIES, bundle)


@pytest.mark.skipif(os.name == "nt", reason="Creating symbolic links needs privileges on Windows")
def test_asset_files_refuse_links(tmp_path: Path) -> None:
    assets, bundle = _asset_tree(tmp_path)
    (assets / "git-sign/link.exe").symlink_to(assets / "git-sign/alysis-git-ssh-sign.exe")
    with pytest.raises(ValueError, match="cannot contain links"):
        _hook_module().windows_asset_files(tmp_path, WINDOWS_ONLY_ASSET_DIRECTORIES, bundle)


def test_a_built_wheel_brings_the_file_workers_modules_for_this_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alysis_code import one_file_modules

    monkeypatch.setenv(WHEEL_PLATFORM_ENVIRONMENT, "portable")
    monkeypatch.delenv("ALYSIS_LOCAL_CANDIDATE", raising=False)
    wheel = next(WheelBuilder(str(ROOT)).build(directory=str(tmp_path), versions=["standard"]))
    with ZipFile(wheel) as archive:
        archive.extractall(tmp_path / "installed")
        record = next(name for name in archive.namelist() if name.endswith(".dist-info/RECORD"))
        recorded = archive.read(record).decode()
        assert all(f"{name},sha256=" in recorded for name in ONE_FILE_MODULES)
    assert one_file_modules.loader_code(tmp_path / "installed/alysis_code")
    # Nothing of it stays in the source.
    assert not any((ROOT / "src" / name).exists() for name in ONE_FILE_MODULES)
