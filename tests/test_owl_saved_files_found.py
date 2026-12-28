"""An owl whose conversation no longer shows a file it made still learns that the file exists."""

import json
from contextlib import closing

import pytest

from alysis_code.config import _data_dir
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture


def _look(workspace, monkeypatch, tool, args, *, saved=(), there=()):
    """What ``tool`` returned to an owl with ``saved`` files of its own and ``there`` in its folder."""
    seen = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            results = [m["content"] for m in messages if m.get("role") == "tool"]
            if results:
                seen.append(results[-1])
                return LLMResponse("Εντάξει.", [], {})
            return LLMResponse("", [ToolCall("look", tool, args)], {})

    for name in there:
        (workspace / name).write_text("ρεύμα 210\n", encoding="utf-8")
    with closing(_Engine(workspace, monkeypatch, Model(""))) as host:
        sid, _session = _open(host)
        prompt = _owl_prompt(sid, "direct", "Πόσα είναι τα έξοδά μας;")
        owl = prompt["_meta"]["alysis"]["owlTurn"]["owlId"]
        for name in saved:
            file = _data_dir() / "owl-outputs" / owl / "2026-12-25" / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(b"saved")
        host.call("session/prompt", prompt)
        _terminal(host, sid)
    # The result is quoted to the model as a fenced source.
    return json.loads(seen[0].splitlines()[1])


@pytest.mark.parametrize(
    ("tool", "args"), [("fs_list", {"globs": ["**/*.xlsx"]}), ("search_rg", {"pattern": "έξοδα"})]
)
def test_a_look_that_finds_nothing_names_the_owls_saved_files(workspace, monkeypatch, tool, args):
    result = _look(workspace, monkeypatch, tool, args, saved=["Έξοδα.xlsx"])
    assert result["savedFiles"] == ["Έξοδα.xlsx"], result
    assert "read_owl_file" in result["savedFilesNote"]


def test_a_look_says_nothing_more_when_it_found_something_or_nothing_is_saved(
    workspace, monkeypatch
):
    args = {"globs": ["*.txt"]}
    found = _look(
        workspace, monkeypatch, "fs_list", args, saved=["Έξοδα.xlsx"], there=["notes.txt"]
    )
    assert found["entries"] and "savedFiles" not in found


def test_an_owl_with_no_saved_files_gets_the_plain_result(workspace, monkeypatch):
    result = _look(workspace, monkeypatch, "fs_list", {"globs": ["*.xlsx"]})
    assert result["entries"] == [] and "savedFiles" not in result
