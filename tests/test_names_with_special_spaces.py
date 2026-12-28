"""File tools find a name with special spaces, quotes or dashes that was typed with plain ones."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from alysis_code.agent_loop import AgentRuntimeError
from alysis_code.tools.fs import FsError
from tests.test_fs_file_ops_tool import _build_tools

NAMES = [
    # macOS writes a narrow no-break space before AM and PM in every screenshot's name.
    ("Screenshot 2026-12-26 at 10.00.00\u202fAM.txt", "Screenshot 2026-12-26 at 10.00.00 AM.txt"),
    ("Capture d’écran.txt", "Capture d'écran.txt"),
    ("Τιμές 2020–2021.txt", "Τιμές 2020-2021.txt"),
    ("議事録\u30001月.txt", "議事録 1月.txt"),
]


@pytest.mark.parametrize(("stored", "asked"), NAMES)
def test_reading_changing_and_moving_find_the_file(tmp_path: Path, stored: str, asked: str) -> None:
    folder = tmp_path / "Bilder\u00a01"
    folder.mkdir()
    (folder / stored).write_text("a\n", encoding="utf-8")
    tools = _build_tools(tmp_path)
    path = f"Bilder 1/{asked}"

    assert tools["fs_read"].run({"path": path})["content"] == "a\n"
    tools["fs_edit"].run(
        {"path": path, "edits": [{"op": "replace_exact", "target": "a", "replacement": "b"}]}
    )
    tools["fs_move"].run({"source_path": path, "destination_path": "new.txt"})

    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "b\n"
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize(("stored", "asked"), NAMES)
def test_a_new_name_is_never_taken_for_the_one_it_resembles(
    tmp_path: Path, stored: str, asked: str
) -> None:
    (tmp_path / stored).write_text("a", encoding="utf-8")
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    tools = _build_tools(tmp_path)

    assert tools["fs_write"].run({"path": asked, "content": "new"})["created"] is True
    tools["fs_delete"].run({"path": asked})
    tools["fs_move"].run({"source_path": "b.txt", "destination_path": asked})

    assert (tmp_path / stored).read_text(encoding="utf-8") == "a"
    assert (tmp_path / asked).read_text(encoding="utf-8") == "b"


def test_a_new_file_goes_into_the_folder_that_is_there(tmp_path: Path) -> None:
    (tmp_path / "Prix\u00a02026").mkdir()
    tools = _build_tools(tmp_path)

    tools["fs_write"].run({"path": "Prix 2026/été/a.txt", "content": "a"})

    assert [path.name for path in tmp_path.iterdir()] == ["Prix\u00a02026"]
    assert (tmp_path / "Prix\u00a02026" / "été" / "a.txt").exists()


@pytest.mark.parametrize(("stored", "asked"), NAMES)
def test_deleting_takes_the_exact_name(tmp_path: Path, stored: str, asked: str) -> None:
    (tmp_path / stored).write_text("a", encoding="utf-8")
    tools = _build_tools(tmp_path)

    with pytest.raises(AgentRuntimeError, match="give exactly that path") as refused:
        tools["fs_delete"].run({"path": asked})
    assert repr(stored) in str(refused.value)
    assert (tmp_path / stored).exists()

    tools["fs_delete"].run({"path": stored})
    assert not (tmp_path / stored).exists()


def test_several_alike_names_are_not_guessed(tmp_path: Path) -> None:
    for space in ("\u00a0", "\u202f"):
        (tmp_path / f"a{space}b.txt").write_text(ascii(space), encoding="utf-8")
    tools = _build_tools(tmp_path)

    with pytest.raises((AgentRuntimeError, FsError), match="Not found"):
        tools["fs_read"].run({"path": "a b.txt"})
    assert tools["fs_read"].run({"path": "a\u202fb.txt"})["content"] == ascii("\u202f")


@pytest.mark.skipif(sys.platform == "win32", reason="requires unprivileged symlink creation")
def test_a_link_with_such_a_name_stays_inside_and_is_not_moved(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (tmp_path / "secret.txt").write_text("secret", encoding="utf-8")
    (root / "real.txt").write_text("a", encoding="utf-8")
    (root / "out\u00a01.txt").symlink_to(tmp_path / "secret.txt")
    (root / "in\u00a01.txt").symlink_to(root / "real.txt")
    tools = _build_tools(root)

    with pytest.raises((AgentRuntimeError, FsError), match="escapes"):
        tools["fs_read"].run({"path": "out 1.txt"})
    with pytest.raises(AgentRuntimeError, match="is a link to"):
        tools["fs_move"].run({"source_path": "in 1.txt", "destination_path": "x.txt"})
    assert (root / "real.txt").exists()
