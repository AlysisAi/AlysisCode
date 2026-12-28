"""After an edit the changed place comes back, so the file needn't be read again."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from alysis_code.agent.tools_assembly import _edited_text, build_tools
from alysis_code.config import AppConfig
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision, NoopSurface


class _Allows(NoopSurface):
    def request_approval(self, request):
        return ApprovalDecision(True)


def _tools(root: Path) -> dict:
    store = SessionStore(
        enabled=False, sessions_dir=root / ".s", session_id="s", cwd=str(root), repo_root=str(root)
    )
    return build_tools(
        root=root,
        console=None,
        store=store,
        mode="auto",
        yes=True,
        cfg=AppConfig(model="test-model"),
        subagents_enabled=False,
        surface=_Allows(),
    )


def _change(tools: dict, path: str, old: str, new: str) -> dict:
    edits = [{"op": "replace_exact", "target": old, "replacement": new}]
    return tools["fs_edit"].run({"path": path, "edits": edits})


@pytest.mark.parametrize(
    ("before", "old", "new", "place"),
    [
        ("Lunes\nDomingo: cerrado\nFin\n", "cerrado", "de 9 a 13 h", "Domingo: de 9 a 13 h\n"),
        ("α\r\nΚυριακή κλειστά\r\nω\r\n", "κλειστά", "ανοιχτά", "Κυριακή ανοιχτά\r\n"),
        ("月\n日曜\u2028休み\n火\n", "休み", "営業", "日曜\u2028営業\n"),
    ],
)
def test_an_edit_shows_the_changed_place(tmp_path, before, old, new, place) -> None:
    (tmp_path / "a.txt").write_bytes(before.encode())
    tools = _tools(tmp_path)
    tools["fs_read"].run({"path": "a.txt"})
    [shown] = _change(tools, "a.txt", old, new)["now_in_file"]
    text = (tmp_path / "a.txt").read_bytes().decode()
    assert shown["start_line"] == 1
    assert place in shown["content"]
    assert shown["content"] == text


def test_a_second_edit_shows_its_place_too(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("".join(f"{n}\n" for n in range(1, 40)))
    tools = _tools(tmp_path)
    tools["fs_read"].run({"path": "a.txt"})
    _change(tools, "a.txt", "5\n6\n", "five\nsix\n")
    result = _change(tools, "a.txt", "20\n", "zwanzig\n")
    assert result["now_in_file"] == [{"start_line": 19, "content": "19\nzwanzig\n21\n"}]


def test_a_file_that_was_not_read_shows_nothing_more(tmp_path) -> None:
    (tmp_path / "a.txt").write_text("private\nhours\n")
    assert "now_in_file" not in _change(_tools(tmp_path), "a.txt", "hours", "open")


def test_a_sensitive_file_shows_nothing(tmp_path) -> None:
    (tmp_path / ".env").write_text("NAME=a\nTOKEN=verysecretvalue\n")
    tools = _tools(tmp_path)
    tools["fs_read"].run({"path": ".env"})
    result = _change(tools, ".env", "NAME=a", "NAME=b")
    assert result["changed"] is True
    assert "now_in_file" not in result


def test_places_far_apart_come_separately_and_near_ones_together() -> None:
    old = "".join(f"{n}\n" for n in range(1, 31))
    new = old.replace("\n5\n", "\nx\n").replace("\n7\n", "\ny\n").replace("\n25\n", "\n")
    assert _edited_text(old, new) == [
        {"start_line": 4, "content": "4\nx\n6\ny\n8\n"},
        {"start_line": 24, "content": "24\n26\n"},
    ]


def test_long_changes_and_huge_files_cost_nothing() -> None:
    assert _edited_text("a\n", "b" * 5_000) == []
    old = "same\n" * 200_000
    started = time.monotonic()
    assert _edited_text(old, "first\n" + old + "last\n") == [
        {"start_line": 1, "content": "first\nsame\n"},
        {"start_line": 200_001, "content": "same\nlast\n"},
    ]
    assert _edited_text(old, old + "last\n") == [{"start_line": 200_000, "content": "same\nlast\n"}]
    assert time.monotonic() - started < 5
