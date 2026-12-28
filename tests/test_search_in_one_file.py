"""A search can be aimed at one file, and a wrong place is named instead of a riddle."""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig


@pytest.fixture()
def project(tmp_path: Path) -> Path:
    root = tmp_path / "έργο"
    (root / "νέα σελίδα").mkdir(parents=True)
    (root / "νέα σελίδα" / "τιμές [1].py").write_text("def καφές():\n    return 3\n", "utf-8")
    (root / "other.py").write_text("def καφές():\n    return 4\n", "utf-8")
    return root


@pytest.fixture(params=["auto", "fullaccess"])
def tools(project: Path, request: pytest.FixtureRequest) -> Iterator[dict[str, Any]]:
    session = create_session(
        cfg=AppConfig(model="test-model"),
        root=project,
        mode=request.param,
        yes=False,
        max_steps=4,
        no_log=True,
        api_key_override="override-key",
    )
    try:
        yield session.tools
    finally:
        session.close()


@pytest.mark.parametrize("absolute", [False, True])
def test_only_the_named_file_is_searched(
    tools: dict[str, Any], project: Path, absolute: bool
) -> None:
    name = "νέα σελίδα/τιμές [1].py"
    place = str(project / name) if absolute else name

    found = tools["search_rg"].run({"pattern": "καφές", "root_path": place})
    symbols = tools["symbol_search"].run({"query": "καφές", "root_path": place})

    assert [(hit["path"], hit["line"]) for hit in found["matches"]] == [(name, 1)]
    assert [hit["path"] for hit in symbols["matches"]] == [name]


@pytest.mark.parametrize("name", ["search_rg", "symbol_search", "fs_list"])
def test_a_place_that_is_not_there_is_named(tools: dict[str, Any], name: str) -> None:
    with pytest.raises(Exception, match="Not found: λείπει"):
        tools[name].run({"pattern": "x", "query": "x", "root_path": "λείπει"})


def test_a_listing_says_when_it_was_given_a_file(tools: dict[str, Any]) -> None:
    with pytest.raises(Exception, match=r"other\.py is a file, not a folder"):
        tools["fs_list"].run({"root_path": "other.py"})


@pytest.mark.parametrize("aim", [".env", "settings.txt"])
@pytest.mark.parametrize("name", ["search_rg", "symbol_search"])
def test_a_file_with_secrets_is_left_to_the_tool_that_asks(
    tools: dict[str, Any], project: Path, name: str, aim: str
) -> None:
    (project / ".env").write_text("KEY=hidden-value\n", "utf-8")
    if aim != ".env":
        try:
            os.symlink(project / ".env", project / aim)
        except OSError:
            pytest.skip("this account can't make links")

    with pytest.raises(Exception, match="may hold secrets") as refused:
        tools[name].run({"pattern": "KEY", "query": "KEY", "root_path": aim})

    assert "hidden-value" not in str(refused.value)


def test_a_file_that_is_also_somewhere_else_stays_closed(
    tools: dict[str, Any], project: Path, tmp_path: Path
) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_text("καφές\n", "utf-8")
    os.link(outside, project / "inside.txt")

    with pytest.raises(Exception, match="hard-linked"):
        tools["search_rg"].run({"pattern": "καφές", "root_path": "inside.txt"})
