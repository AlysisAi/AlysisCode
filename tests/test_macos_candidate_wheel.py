import shutil
from pathlib import Path

import pytest
from _windows_package_data import add_windows_package_data

import hatch_build

REPOSITORY = Path(__file__).resolve().parents[1]


@pytest.fixture
def tmp_path(tmp_path):
    """A source root with what the build hook reads: which wheel to make and its Windows files."""
    module = tmp_path / "src/alysis_code/wheel_platforms.py"
    module.parent.mkdir(parents=True)
    shutil.copy2(REPOSITORY / "src/alysis_code/wheel_platforms.py", module)
    add_windows_package_data(tmp_path, helper_bundle=True)
    return tmp_path


def test_local_mac_wheel_cannot_claim_windows_or_release_qualification(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_LOCAL_CANDIDATE", "1")
    monkeypatch.delenv("ALYSIS_WINDOWS_SANDBOX_BUNDLE", raising=False)
    monkeypatch.setattr(hatch_build.sys, "platform", "darwin")
    monkeypatch.setattr(hatch_build.sysconfig, "get_platform", lambda: "macosx-11.0-arm64")
    hook = hatch_build.CustomBuildHook(str(tmp_path), {}, None, None, "unused", "wheel")
    data = {}
    hook.initialize("standard", data)
    assert data["tag"] == "py3-none-macosx_11_0_arm64"
    assert data["pure_python"] is False
    monkeypatch.setenv("ALYSIS_RELEASE_BUILD", "1")
    with pytest.raises(ValueError, match="non-release"):
        hook.initialize("standard", {})


def test_windows_candidate_still_requires_native_bundle(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_LOCAL_CANDIDATE", "1")
    monkeypatch.delenv("ALYSIS_WINDOWS_SANDBOX_BUNDLE", raising=False)
    monkeypatch.setattr(hatch_build.sys, "platform", "win32")
    hook = hatch_build.CustomBuildHook(str(tmp_path), {}, None, None, "unused", "wheel")
    with pytest.raises(ValueError, match="bundle and independent"):
        hook.initialize("standard", {})
