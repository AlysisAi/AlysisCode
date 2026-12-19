"""Package data that only Windows installs receive.

The Windows sandbox helper, the contained Git signer and the bundled portable Git
run only on Windows. Releases publish two wheels from one sdist: a portable wheel
for every other platform without these folders, and a wheel tagged for Windows
that carries them. Python installers pick the Windows wheel on Windows because a
platform tag outranks ``py3-none-any``.
"""

from __future__ import annotations

WINDOWS_ONLY_ASSET_DIRECTORIES = ("git-sign", "windows-git", "windows-mxc")
WINDOWS_PLATFORM_TAGS = ("win32", "win_amd64", "win_arm64")
WINDOWS_WHEEL_TAG = "py3-none-" + ".".join(WINDOWS_PLATFORM_TAGS)
PORTABLE_WHEEL_TAG = "py3-none-any"

# Build-time choice read by hatch_build.py. Unset keeps one wheel with everything.
WHEEL_PLATFORM_ENVIRONMENT = "ALYSIS_WHEEL_PLATFORM"
WHEEL_PLATFORMS = ("all", "portable", "windows")


def windows_asset_member(name: str) -> bool:
    """Whether a package-relative path such as ``alysis_code/assets/x`` is Windows-only."""
    return any(
        name.startswith(f"alysis_code/assets/{directory}/")
        for directory in WINDOWS_ONLY_ASSET_DIRECTORIES
    )
