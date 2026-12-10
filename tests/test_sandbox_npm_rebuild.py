from __future__ import annotations

import importlib.util
import io
import json
import tarfile
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/sandbox/npm-rebuild/build.py"
SPEC = importlib.util.spec_from_file_location("npm_rebuild", SCRIPT)
assert SPEC is not None and SPEC.loader is not None
BUILDER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(BUILDER)


@pytest.mark.parametrize(
    "name", ["../escape", "/tmp/escape", "package/../escape", "package\\escape"]
)
def test_distribution_rejects_paths_outside_package(tmp_path: Path, name: str) -> None:
    archive = tmp_path / "bad.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        info = tarfile.TarInfo(name)
        info.size = 1
        bundle.addfile(info, io.BytesIO(b"x"))
    with pytest.raises(ValueError, match="Unexpected npm archive member"):
        BUILDER.extract_distribution(archive, tmp_path / "extract", dependencies=True)
    assert not (tmp_path / "escape").exists()


def test_distribution_rejects_symlinks(tmp_path: Path) -> None:
    archive = tmp_path / "bad.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        info = tarfile.TarInfo("package/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "../../outside"
        bundle.addfile(info)
    with pytest.raises(ValueError, match="Unexpected npm archive member"):
        BUILDER.extract_distribution(archive, tmp_path / "extract", dependencies=True)


def test_runtime_source_excludes_all_original_dependencies(tmp_path: Path) -> None:
    archive = tmp_path / "upstream.tgz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name in ("package/LICENSE", "package/lib/npm.js", "package/node_modules/old/index.js"):
            info = tarfile.TarInfo(name)
            info.size = 1
            bundle.addfile(info, io.BytesIO(b"x"))
    BUILDER.extract_distribution(archive, tmp_path / "runtime", dependencies=False)
    root = tmp_path / "runtime/package"
    assert (root / "LICENSE").read_bytes() == b"x"
    assert (root / "lib/npm.js").read_bytes() == b"x"
    assert not (root / "node_modules").exists()


def test_lock_retains_only_integrity_bound_registry_packages() -> None:
    lock = json.loads((SCRIPT.parent / "package-lock.json").read_text())
    for name, package in lock["packages"].items():
        if not name:
            continue
        assert name.startswith("node_modules/")
        if package["resolved"] == BUILDER.SECURITY_FIXES["picomatch"]:
            assert package["version"] == "4.0.8-alysis.1"
            assert (
                BUILDER.sha256(SCRIPT.parent / "vendor" / BUILDER.VENDOR_ARCHIVE)
                == BUILDER.VENDOR_SHA256
            )
        else:
            assert package["resolved"].startswith("https://registry.npmjs.org/")
        assert package["integrity"].startswith("sha512-")
        assert not package.get("link")
        assert not package.get("dev")


def test_security_regressions_are_available_inside_the_restricted_image_context() -> None:
    sandbox = SCRIPT.parent.parent
    rules = (sandbox / "Dockerfile.dockerignore").read_text().splitlines()
    assert "!scripts/security/" in rules
    assert "!scripts/security/test-picomatch.cjs" in rules
    assert "!scripts/security/**" not in rules
    assert "COPY scripts/security/test-picomatch.cjs" in (sandbox / "Dockerfile").read_text()


def test_tar_upgrade_keeps_one_audited_registry_version_and_validates_rebuilt_callers() -> None:
    lock = json.loads((SCRIPT.parent / "package-lock.json").read_text())
    manifest = json.loads((SCRIPT.parent / "package.json").read_text())
    tar_packages = [package for path, package in lock["packages"].items() if path.endswith("/tar")]
    assert len(tar_packages) == 1
    assert tar_packages[0]["version"] == manifest["dependencies"]["tar"]
    assert tar_packages[0]["version"] == BUILDER.SECURITY_FIXES["tar"]
    assert tar_packages[0]["resolved"].startswith("https://registry.npmjs.org/tar/")
    hashes = json.loads((SCRIPT.parent / "tar-v8-callers.json").read_text())
    diff = (SCRIPT.parent / "tar-v8-callers.patch").read_text()
    assert set(hashes) == {
        line.split("+++ b/", 1)[1] for line in diff.splitlines() if line.startswith("+++ b/")
    }
    assert all(
        len(before) == len(after) == 64 and before != after for before, after in hashes.values()
    )
