"""Refuse to publish a CLI package without its exact offline sandbox payload."""

import ast
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import sysconfig
import tempfile
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


def load_source_module(name, path):
    spec = spec_from_file_location(name, path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def candidate_file(path, limit):
    """Read bounded, ordinary candidate inputs without following aliases."""
    if not path.is_absolute():
        raise ValueError("Local sandbox candidate requires an absolute path")
    for item in (path, *path.parents):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or (
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            raise ValueError("Local sandbox candidate cannot traverse links or reparse points")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > limit:
        raise ValueError("Local sandbox candidate requires bounded single-link files")
    return path.read_bytes()


def require_clean_candidate(root, source_commit):
    """Permit only the official generator's data-only stamp for this clean commit.

    The native inventory still binds the exact stamp bytes before and after the
    build. Untracked/staged files, executable stamp code and other edits refuse.
    """
    status = subprocess.check_output(["git", "status", "--porcelain", "-z"], cwd=root)
    if not status:
        return
    if status != b" M src/alysis_code/_build_info.py\0":
        raise ValueError("Local sandbox candidate packaging requires a clean committed checkout")
    path = root / "src/alysis_code/_build_info.py"
    values = {}
    try:
        tree = ast.parse(candidate_file(path, 64 * 1024).decode("utf-8"))
        for index, statement in enumerate(tree.body):
            if (
                index == 0
                and isinstance(statement, ast.Expr)
                and isinstance(statement.value, ast.Constant)
                and isinstance(statement.value.value, str)
            ):
                continue
            if (
                not isinstance(statement, ast.Assign)
                or len(statement.targets) != 1
                or not isinstance(statement.targets[0], ast.Name)
            ):
                raise ValueError("Build stamp must contain only generated constants")
            name = statement.targets[0].id
            if name in values:
                raise ValueError("Duplicate build stamp constant")
            values[name] = ast.literal_eval(statement.value)
        subject = (
            subprocess.check_output(["git", "show", "-s", "--format=%s", "HEAD"], cwd=root)
            .decode()
            .strip()
        )
        main = subprocess.run(
            ["git", "rev-parse", "refs/remotes/origin/main"],
            cwd=root,
            capture_output=True,
            text=True,
        )
        allowed_main = {"unavailable"}
        if main.returncode == 0:
            allowed_main.add(main.stdout.strip())
        if (
            set(values)
            != {
                "BUILD_COMMIT",
                "BUILD_COMMIT_SUBJECT",
                "BUILD_TIMESTAMP",
                "BUILD_DIRTY",
                "BUILD_SOURCE",
                "BUILD_RESOLVED_ORIGIN_MAIN",
                "BUILD_INFO_SCHEMA_VERSION",
            }
            or values["BUILD_COMMIT"] != source_commit
            or values["BUILD_COMMIT_SUBJECT"] != subject
            or values["BUILD_DIRTY"] is not False
            or values["BUILD_SOURCE"] != "git"
            or type(values["BUILD_INFO_SCHEMA_VERSION"]) is not int
            or values["BUILD_INFO_SCHEMA_VERSION"] != 2
            or values["BUILD_RESOLVED_ORIGIN_MAIN"] not in allowed_main
            or not isinstance(values["BUILD_TIMESTAMP"], str)
            or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", values["BUILD_TIMESTAMP"])
        ):
            raise ValueError("Build stamp does not identify the clean current commit")
    except (KeyError, SyntaxError, TypeError, UnicodeError, ValueError) as error:
        raise ValueError(
            "Local sandbox candidate requires a valid generated build stamp"
        ) from error


def wheel_platform(root):
    """The wheel a standard build makes: everything, the portable part, or the Windows one."""
    platforms = load_source_module(
        "_alysis_wheel_platforms", Path(root) / "src/alysis_code/wheel_platforms.py"
    )
    choice = os.environ.get(platforms.WHEEL_PLATFORM_ENVIRONMENT, "") or "all"
    if choice not in platforms.WHEEL_PLATFORMS:
        raise ValueError(
            f"{platforms.WHEEL_PLATFORM_ENVIRONMENT} must be one of "
            + ", ".join(platforms.WHEEL_PLATFORMS)
        )
    return platforms, choice


def windows_asset_files(root, directories, bundle_files):
    """Map each Windows-only package file to its wheel path, refusing links and strays.

    The folders are excluded from the wheel target and forced back in here, so an
    untracked file in them would otherwise ship. Bundled Git and the sandbox helper
    carry their own inventories; the files on disk must be exactly those.
    """
    assets = Path(root) / "src/alysis_code/assets"
    forced = {}
    for directory in directories:
        base = assets / directory
        names = set()
        for path in sorted(base.rglob("*")):
            info = path.lstat()
            if stat.S_ISLNK(info.st_mode) or (
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise ValueError(f"Windows package data cannot contain links: {path}")
            if stat.S_ISDIR(info.st_mode):
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Windows package data must be ordinary files: {path}")
            relative = path.relative_to(base).as_posix()
            names.add(relative)
            forced[str(path)] = f"alysis_code/assets/{directory}/{relative}"
        if not names:
            raise ValueError(f"Windows package data is missing: {directory}")
        if directory == "windows-git":
            manifest = json.loads((base / "bundle-manifest.json").read_text(encoding="utf-8"))
            expected = set(manifest["files"]) | {"bundle-manifest.json"}
        elif directory == "windows-mxc":
            expected = set(bundle_files)
        else:
            continue
        if names != expected:
            raise ValueError(
                f"Windows package data does not match its inventory: {directory}: "
                + ", ".join(sorted(names ^ expected)[:5])
            )
    return forced


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version, build_data):
        platforms, platform = wheel_platform(self.root)
        standard_wheel = self.target_name == "wheel" and version == "standard"
        self.initialize_platform(version, build_data, platforms, platform, standard_wheel)
        if standard_wheel:
            self.include_one_file_modules(build_data)

    def include_one_file_modules(self, build_data):
        """The modules of the file worker and of the engine's start, each in one file, for the
        Python that builds this wheel."""
        package = Path(self.root) / "src/alysis_code"
        modules = load_source_module("_alysis_one_file_modules", package / "one_file_modules.py")
        self._one_file_temp = tempfile.TemporaryDirectory(prefix="alysis-one-file-modules-")
        forced = build_data.setdefault("force_include", {})
        for path in modules.write_with_own_python(package, Path(self._one_file_temp.name)):
            forced[str(path)] = f"alysis_code/{path.name}"

    def initialize_platform(self, version, build_data, platforms, platform, standard_wheel):
        if os.environ.get("ALYSIS_LOCAL_CANDIDATE") == "1":
            if platform != "all":
                raise ValueError(
                    f"Local candidates carry every platform's files; unset "
                    f"{platforms.WHEEL_PLATFORM_ENVIRONMENT}"
                )
            if sys.platform == "darwin" and not os.environ.get("ALYSIS_WINDOWS_SANDBOX_BUNDLE"):
                if (
                    self.target_name != "wheel"
                    or version != "standard"
                    or any(
                        os.environ.get(name) == "1"
                        for name in (
                            "ALYSIS_RELEASE_CANDIDATE",
                            "ALYSIS_WINDOWS_RELEASE",
                            "ALYSIS_RELEASE_BUILD",
                        )
                    )
                ):
                    raise ValueError(
                        "Local Mac candidates support standard non-release wheels only"
                    )
                # The candidate is usable only on this Mac platform. Windows
                # payload qualification is separate; never emit a universal
                # wheel claiming the changed Windows source/payload is verified.
                platform_tag = sysconfig.get_platform().replace("-", "_").replace(".", "_")
                build_data["tag"] = "py3-none-" + platform_tag
                build_data["pure_python"] = False
                self.include_windows_assets(platforms, build_data)
                return
            self.initialize_candidate(version, build_data)
            # The candidate supplies its own sandbox helper files.
            self.include_windows_assets(platforms, build_data, skip={"windows-mxc"})
            return
        module_path = Path(self.root) / "src/alysis_code/windows_mxc_bundle.py"
        spec = spec_from_file_location("_alysis_windows_bundle_build", module_path)
        module = module_from_spec(spec)
        spec.loader.exec_module(module)
        module.verify_bundle()
        if (Path(self.root) / "native/windows-sandbox").is_dir():
            inventory = json.loads((module.BUNDLE_ROOT / "SOURCE.json").read_text())
            for name, expected in inventory["files"].items():
                if not name.startswith("native/windows-sandbox/") and name not in {
                    "src/alysis_code/windows_mxc_contract.py",
                    "scripts/build_windows_mxc.py",
                }:
                    continue
                actual = hashlib.sha256((Path(self.root) / name).read_bytes()).hexdigest()
                if actual != expected:
                    raise ValueError(
                        f"Rebuild/sign the bundled sandbox after native source changes: {name}"
                    )
        if not standard_wheel or platform == "portable":
            return
        self.include_windows_assets(platforms, build_data, bundle_files=module.BUNDLE_FILES)
        if platform == "windows":
            build_data["tag"] = platforms.WINDOWS_WHEEL_TAG
            build_data["pure_python"] = False

    def include_windows_assets(self, platforms, build_data, skip=(), bundle_files=None):
        if bundle_files is None:
            bundle = load_source_module(
                "_alysis_windows_bundle_files",
                Path(self.root) / "src/alysis_code/windows_mxc_bundle.py",
            )
            bundle_files = bundle.BUNDLE_FILES
        directories = [
            name for name in platforms.WINDOWS_ONLY_ASSET_DIRECTORIES if name not in skip
        ]
        build_data.setdefault("force_include", {}).update(
            windows_asset_files(self.root, directories, bundle_files)
        )

    def initialize_candidate(self, version, build_data):
        """Package a real local build without changing any checked-in release pins."""
        if any(
            os.environ.get(name) == "1"
            for name in ("ALYSIS_RELEASE_CANDIDATE", "ALYSIS_WINDOWS_RELEASE")
        ):
            raise ValueError("Local sandbox candidates cannot be used for release packaging")
        if self.target_name != "wheel" or version != "standard":
            raise ValueError("Local sandbox candidates support standard wheels only, not releases")
        configured = os.environ.get("ALYSIS_WINDOWS_SANDBOX_BUNDLE", "")
        expected = os.environ.get("ALYSIS_WINDOWS_SANDBOX_BUNDLE_SHA256", "")
        if not configured or not re.fullmatch(r"[a-f0-9]{64}", expected):
            raise ValueError("Local sandbox candidate requires a bundle and independent SHA-256")
        root = Path(self.root)
        candidate = Path(configured)
        payload = {
            "alysis-sandbox.exe": candidate_file(
                candidate / "alysis-sandbox.exe", 32 * 1024 * 1024
            ),
            "SOURCE.json": candidate_file(candidate / "SOURCE.json", 4 * 1024 * 1024),
            "manifest.json": candidate_file(candidate / "manifest.json", 1024 * 1024),
            "LICENSE.mxc": candidate_file(root / "native/windows-sandbox/LICENSE.mxc", 1024 * 1024),
        }
        raw = json.loads(payload["manifest.json"])
        inventory = json.loads(payload["SOURCE.json"])
        builder = load_source_module(
            "_alysis_mxc_builder", root / "src/alysis_code/windows_mxc_candidate_builder.py"
        )
        if any(raw.get(key) != value for key, value in builder.helper_contract().items()):
            raise ValueError("Local sandbox candidate policy contract does not match this engine")
        binary = payload["alysis-sandbox.exe"]
        pe_offset = int.from_bytes(binary[60:64], "little")
        if (
            len(binary) < 128
            or binary[:2] != b"MZ"
            or binary[pe_offset : pe_offset + 6] != b"PE\0\0\x64\x86"
            or raw.get("platform") != "win32-x64"
            or hashlib.sha256(binary).hexdigest() != expected
            or raw.get("sha256") != expected
        ):
            raise ValueError(
                "Local sandbox candidate binary does not match the independent x64 pin"
            )
        if (
            hashlib.sha256(payload["SOURCE.json"]).hexdigest() != raw.get("source_inventory_sha256")
            or inventory != builder.source_inventory(root)
            or raw.get("source_commit") != inventory.get("source_commit")
            or "hatch_build.py" not in inventory.get("files", {})
        ):
            raise ValueError(
                "Local sandbox candidate provenance does not match this source checkout"
            )
        require_clean_candidate(root, inventory["source_commit"])
        self._candidate_inventory = inventory
        self._candidate_builder = builder
        self._candidate_temp = tempfile.TemporaryDirectory(prefix="alysis-local-mxc-wheel-")
        staging = Path(self._candidate_temp.name)
        forced = build_data.setdefault("force_include", {})
        for name, data in payload.items():
            destination = staging / name
            destination.write_bytes(data)
            forced[str(destination)] = f"alysis_code/assets/windows-mxc/{name}"
        marker = {
            "schema_version": 1,
            "qualification": "prototype-unqualified",
            "source_commit": inventory["source_commit"],
            "helper_bytes": len(binary),
            "files": {name: hashlib.sha256(data).hexdigest() for name, data in payload.items()},
        }
        marker_path = staging / "_windows_mxc_local.json"
        marker_path.write_text(json.dumps(marker, indent=2) + "\n", encoding="utf-8")
        forced[str(marker_path)] = "alysis_code/_windows_mxc_local.json"

    def finalize(self, version, build_data, artifact_path):
        if hasattr(self, "_one_file_temp"):
            self._one_file_temp.cleanup()
        if not hasattr(self, "_candidate_temp"):
            return
        try:
            if (
                self._candidate_builder.source_inventory(Path(self.root))
                != self._candidate_inventory
            ):
                raise ValueError("Local sandbox candidate sources changed while building the wheel")
        finally:
            self._candidate_temp.cleanup()
