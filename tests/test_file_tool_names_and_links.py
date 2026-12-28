"""File tools with long names, links, and drives that have no hard links."""

from __future__ import annotations

import errno
import io
import os
import sys
from pathlib import Path

import pytest
from rich.console import Console

from alysis_code.agent_loop import AgentRuntimeError, build_tools
from alysis_code.config import AppConfig
from alysis_code.session_store import SessionStore
from alysis_code.tools.fs import FsError, fs_copy, fs_delete, fs_edit, fs_move, fs_write

_EDIT = [{"op": "replace_exact", "target": "a", "replacement": "β"}]


@pytest.mark.parametrize("name", ["έ" * 125 + ".txt", "報" * 83 + ".md", "x" * 251 + ".txt"])
def test_a_file_with_the_longest_name_can_be_changed(tmp_path: Path, name: str) -> None:
    fs_write(root=tmp_path, path=name, content="a")
    fs_edit(root=tmp_path, path=name, edits=_EDIT)
    assert (tmp_path / name).read_text(encoding="utf-8") == "β"
    fs_move(root=tmp_path, source_path=name, destination_path="other.txt")
    fs_copy(root=tmp_path, source_path="other.txt", destination_path=name)
    fs_delete(root=tmp_path, path=name)
    assert [path.name for path in tmp_path.iterdir()] == ["other.txt"]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux publication path")
@pytest.mark.parametrize("code", [errno.EPERM, errno.EOPNOTSUPP])
def test_files_can_be_changed_on_a_drive_without_hard_links(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    def refuse(*_args: object, **_kwargs: object) -> None:
        raise OSError(code, os.strerror(code))

    monkeypatch.setattr(os, "link", refuse)
    fs_write(root=tmp_path, path="Σημειώσεις.txt", content="a")
    fs_edit(root=tmp_path, path="Σημειώσεις.txt", edits=_EDIT)
    fs_copy(root=tmp_path, source_path="Σημειώσεις.txt", destination_path="copy.txt")
    with pytest.raises(FsError, match="overwrite is false"):
        fs_move(root=tmp_path, source_path="copy.txt", destination_path="Σημειώσεις.txt")
    fs_move(root=tmp_path, source_path="copy.txt", destination_path="moved.txt")
    assert sorted(path.name for path in tmp_path.iterdir()) == ["moved.txt", "Σημειώσεις.txt"]
    assert (tmp_path / "moved.txt").read_text(encoding="utf-8") == "β"


@pytest.mark.skipif(os.name == "nt", reason="requires unprivileged symlink creation")
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("fs_delete", {"path": "τρέχον.txt"}),
        ("fs_delete", {"paths": ["τρέχον.txt"]}),
        ("fs_move", {"source_path": "τρέχον.txt", "destination_path": "new.txt"}),
    ],
)
def test_a_link_is_not_mistaken_for_the_file_it_points_to(
    tmp_path: Path, tool: str, arguments: dict
) -> None:
    (tmp_path / "real.txt").write_text("keep", encoding="utf-8")
    (tmp_path / "τρέχον.txt").symlink_to("real.txt")
    tools = build_tools(
        root=tmp_path,
        console=Console(file=io.StringIO(), force_terminal=False),
        store=SessionStore(
            enabled=False,
            sessions_dir=tmp_path / "sessions",
            session_id="links",
            cwd=str(tmp_path),
            repo_root=str(tmp_path),
        ),
        mode="auto",
        yes=True,
        cfg=AppConfig(model="test-model"),
        non_interactive=True,
    )
    with pytest.raises(AgentRuntimeError, match="is a link to real.txt"):
        tools[tool].run(arguments)
    assert (tmp_path / "real.txt").read_text(encoding="utf-8") == "keep"
    assert (tmp_path / "τρέχον.txt").is_symlink()
    # A link whose file is gone: the missing file is not offered as the path to use instead.
    (tmp_path / "real.txt").unlink()
    with pytest.raises(AgentRuntimeError, match="real.txt, which doesn't exist"):
        tools[tool].run(arguments)
