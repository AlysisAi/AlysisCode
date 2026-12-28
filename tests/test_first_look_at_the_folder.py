"""What a chat is told about its folder at the start names the subfolders too."""

from __future__ import annotations

from pathlib import Path

from alysis_code.agent.prompt_context import _repo_summary_data


def test_subfolders_are_named_beside_the_files(tmp_path: Path) -> None:
    (tmp_path / "Αντίγραφα" / "παλιά").mkdir(parents=True)
    (tmp_path / "leer").mkdir()
    (tmp_path / "Rechnung.txt").write_text("1", encoding="utf-8")

    lines = _repo_summary_data(tmp_path).text.splitlines()

    assert sorted(lines[1:]) == ["- Rechnung.txt", "- leer/", "- Αντίγραφα/"]


def test_a_folder_that_holds_only_folders_is_not_called_empty(tmp_path: Path) -> None:
    assert "nothing found" in _repo_summary_data(tmp_path).text
    (tmp_path / "写真").mkdir()

    summary = _repo_summary_data(tmp_path)

    assert "- 写真/\n" in summary.text
    assert summary.top_level_paths == ("写真",)


def test_many_files_never_push_a_folder_out(tmp_path: Path) -> None:
    (tmp_path / "zuletzt").mkdir()
    for number in range(60):
        (tmp_path / f"a{number}.txt").write_text("1", encoding="utf-8")
    assert "- zuletzt/\n" in _repo_summary_data(tmp_path).text
    assert "...(11 more)" in _repo_summary_data(tmp_path).text

    for number in range(300):
        (tmp_path / f"b{number}.txt").write_text("1", encoding="utf-8")
    assert "...(at least 151 more)" in _repo_summary_data(tmp_path).text


def test_a_large_folder_named_build_is_named_though_it_is_not_opened(tmp_path: Path) -> None:
    for name in ("build", "__pycache__"):
        (tmp_path / name).mkdir()
        for number in range(30):
            (tmp_path / name / f"φωτογραφία {number}.jpg").write_text("x", encoding="utf-8")
    assert _repo_summary_data(tmp_path).text == "Repo summary (top-level):\n- build/\n"
