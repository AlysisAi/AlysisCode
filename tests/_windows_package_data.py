"""Windows-only package folders for the synthetic source trees build-hook tests make.

A standard wheel carries the Git signer, the bundled Git and the sandbox helper, and
the build hook refuses one whose folder is missing or differs from its inventory. A
tree that only exercises the hook's other rules gets small stand-ins for the first
two; the helper bundle is copied, since its files are pinned by digest. The hook also
writes the modules of the file worker and of the engine's start into one file each, so the
tree gets a small file worker.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
STAND_IN = b"stand-in for a Windows-only file\n"


def add_windows_package_data(root: Path, *, helper_bundle: bool = False) -> None:
    package = root / "src/alysis_code"
    signer = package / "assets/git-sign"
    signer.mkdir(parents=True, exist_ok=True)
    (signer / "alysis-git-ssh-sign.exe").write_bytes(STAND_IN)
    git = package / "assets/windows-git"
    (git / "cmd").mkdir(parents=True, exist_ok=True)
    (git / "cmd/git.exe").write_bytes(STAND_IN)
    (git / "bundle-manifest.json").write_text(
        json.dumps({"files": ["cmd/git.exe"]}), encoding="utf-8"
    )
    for name in ("one_file_modules.py", "one_file_engine.py"):
        shutil.copy2(REPOSITORY / "src/alysis_code" / name, package)
    (package / "host_read_worker.py").write_text("import json\n", encoding="utf-8")
    if helper_bundle:
        shutil.copy2(
            REPOSITORY / "src/alysis_code/windows_mxc_bundle.py",
            package / "windows_mxc_bundle.py",
        )
        shutil.copytree(
            REPOSITORY / "src/alysis_code/assets/windows-mxc",
            package / "assets/windows-mxc",
            dirs_exist_ok=True,
        )
