"""A model that got lines 1 to 500 of a log of 200,000 told the person that the log ends there."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from alysis_code.agent.turn.read_cache import (
    _maybe_reuse_same_batch_read_result,
    _remember_same_batch_read_result,
    _SameBatchReadReuseCache,
)
from alysis_code.compaction import ToolOutputOffloader
from alysis_code.session_artifacts import SessionArtifactLayout
from alysis_code.tools.fs import fs_read

NAMES = ["server.log", "ημερολόγιο.log", "日誌.log"]


def _log(folder: Path, name: str, lines: int) -> int:
    path = folder / name
    path.write_bytes("".join(f"{number} γραμμή\n" for number in range(1, lines + 1)).encode())
    return path.stat().st_size


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "window",
    [{"start_line": 270, "end_line": 500}, {"start_line": 5}, {"max_lines": 20}, {}],
)
def test_a_part_says_that_the_file_goes_on_and_how_large_it_is(
    tmp_path: Path, name: str, window: dict[str, int]
) -> None:
    size = _log(tmp_path, name, 9_000)
    result = fs_read(root=tmp_path, path=name, **window)
    last = result.get("end_line") or result["returned_range"]["end_line"]
    assert f"goes on after line {last};" in result["rest_of_file"]
    assert f"{size} bytes" in result["rest_of_file"]


@pytest.mark.parametrize(
    "window", [{}, {"start_line": 1, "end_line": 30}, {"start_line": 25}, {"end_line": 900}]
)
def test_a_part_that_holds_the_end_says_nothing(tmp_path: Path, window: dict[str, int]) -> None:
    _log(tmp_path, "κατάλογος.txt", 30)
    assert "rest_of_file" not in fs_read(root=tmp_path, path="κατάλογος.txt", **window)


@pytest.mark.parametrize("first", [{}, {"start_line": 1, "end_line": 30}])
@pytest.mark.parametrize(("end", "goes_on"), [(12, True), (30, False)])
def test_a_part_taken_from_an_earlier_read_says_it_too(
    tmp_path: Path, first: dict[str, int], end: int, goes_on: bool
) -> None:
    _log(tmp_path, "λίστα.txt", 30)
    cache = _SameBatchReadReuseCache()
    _remember_same_batch_read_result(
        root=tmp_path,
        cache=cache,
        tool_name="fs_read",
        arguments={"path": "λίστα.txt", **first},
        result=fs_read(root=tmp_path, path="λίστα.txt", **first),
    )
    part = _maybe_reuse_same_batch_read_result(
        root=tmp_path,
        cache=cache,
        tool_name="fs_read",
        arguments={"path": "λίστα.txt", "start_line": 3, "end_line": end},
    )
    assert part is not None and part["end_line"] == end
    assert ("rest_of_file" in part) is goes_on


def _shown(tmp_path: Path, tool: str, result: dict[str, object], *, room: int = 125_000):
    offloader = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "session"),
        workspace_root=tmp_path,
        threshold_chars=6000,
        preview_chars=2000,
        document_room=lambda: room,
    )
    offloader.start_round()
    return offloader.maybe_offload(
        tool_name=tool,
        tool_call_id="call-1",
        step=1,
        result=result,
        content_json=json.dumps(result, ensure_ascii=False, separators=(",", ":")),
    )


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("window", [{}, {"start_line": 270, "end_line": 800, "max_lines": 600}])
def test_what_was_read_reaches_the_model_whole(
    tmp_path: Path, name: str, window: dict[str, int]
) -> None:
    _log(tmp_path, name, 9_000)
    result = fs_read(root=tmp_path, path=name, **window)
    assert len(result["content"]) > 6000
    shown = _shown(tmp_path, "fs_read", result)
    assert shown.offloaded is False
    assert json.loads(shown.content_for_message) == result


@pytest.mark.parametrize(("max_bytes", "room"), [(200_000, 1_000_000), (12_000, 9_000)])
def test_more_than_a_page_or_than_the_model_can_take_is_stored(
    tmp_path: Path, max_bytes: int, room: int
) -> None:
    _log(tmp_path, "ημερολόγιο.log", 90_000)
    result = fs_read(root=tmp_path, path="ημερολόγιο.log", max_bytes=max_bytes)
    shown = _shown(tmp_path, "fs_read", result, room=room)
    assert shown.offloaded is True
    stub = json.loads(shown.content_for_message)
    assert stub["rest_of_file"] == result["rest_of_file"]
    assert stub["next_range"] == result["next_range"]
