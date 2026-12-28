"""A file saved just as the app closes still gets its card, once, when the conversation goes on."""

from __future__ import annotations

import os
import shutil
from contextlib import closing
from pathlib import Path

import pytest

from alysis_code.acp.owl_files import OwlFileTools
from alysis_code.llm.types import LLMResponse
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_file_delivery import _FileModel
from tests.test_owl_stream_recovery import _open

workspace = _workspace_fixture

SHEET = {
    "name": "Προϋπολογισμός.xlsx",
    "summary": "Ο προϋπολογισμός του Ιουνίου",
    "sheets": [{"name": "Ιούνιος", "rows": [["Είδος", "€"], ["Νοίκι", 700], ["Φαγητό", 300]]}],
}
TEXT = {"name": "list.txt", "text": "Bags", "summary": "List"}


def _cards(host, sid):
    return [event for event in _owl_events(host, sid) if event["type"] == "artifact.created"]


def _load(host, sid):
    params = host.setup("")
    params["_meta"]["alysis"].update(
        owlTurnEvents=True,
        replay=False,
        owlProfile={
            "owlId": "juniper",
            "name": "Alysis Owl",
            "generalAssistant": True,
            "chiefOfStaff": True,
        },
    )
    host.call("session/load", {**params, "sessionId": sid})


def _goes_on(host, sid, turn="go-on"):
    _load(host, sid)
    host.call("session/prompt", _owl_prompt(sid, turn, "Go on."))


def _ended_after_saving(workspace, monkeypatch, tmp_path, output):
    """The engine as a slow computer leaves it: ended after the file was saved, before its card."""
    left = tmp_path / "left"
    results = OwlFileTools._formula_results

    def ended_here(*args):
        shutil.copytree(os.environ["ALYSIS_DATA_DIR"], left)
        return results(*args)

    with monkeypatch.context() as first:
        first.setattr(OwlFileTools, "_formula_results", staticmethod(ended_here))
        with closing(_Engine(workspace, monkeypatch, _FileModel([output], "Done."))) as host:
            sid, _ = _open(host)
            host.call("session/prompt", _owl_prompt(sid, "make", "Make the file."))
            (card,) = _cards(host, sid)
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(left))
    return sid, card, left / "owl-outputs" / card["path"]


@pytest.mark.parametrize("output", [SHEET, TEXT], ids=["workbook", "text"])
def test_the_card_comes_with_the_next_turn_and_only_once(workspace, monkeypatch, tmp_path, output):
    sid, card, path = _ended_after_saving(workspace, monkeypatch, tmp_path, output)
    assert path.is_file()
    model = _Model("It is saved.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        _goes_on(host, sid)
        assert f"{card['name']!r}. Don't make them again." in str(model.requests[-1])
        events = _owl_events(host, sid)
        assert events[0]["type"] == "owl.state" and events[0]["seq"] == 0
        (again,) = _cards(host, sid)
        same = {"artifactId", "name", "summary", "path", "sizeBytes", "mime", "kind", "verified"}
        assert {key: again[key] for key in same} == {key: card[key] for key in same}
        assert again["turnId"] == "go-on"
        assert events[-1]["type"] == "turn.done"
        host.call("session/prompt", _owl_prompt(sid, "later", "Thanks."))
        assert len(_cards(host, sid)) == 1
    with closing(_Engine(workspace, monkeypatch, _Model("Hello."))) as host:
        _goes_on(host, sid, "another-day")
        assert _cards(host, sid) == []


def test_a_card_whose_turn_is_cut_off_as_well_is_handed_over_again(
    workspace, monkeypatch, tmp_path
):
    sid, card, _ = _ended_after_saving(workspace, monkeypatch, tmp_path, TEXT)
    running: list[_Engine] = []

    class _CutOff(_Model):
        def chat(self, *, messages, **kwargs):
            running[0]._to_agent.close()
            assert running[0].agent._closed.wait(10)
            return super().chat(messages=messages, **kwargs)

    with closing(_Engine(workspace, monkeypatch, _CutOff("It is saved."))) as host:
        running.append(host)
        _load(host, sid)
        host.request("session/prompt", _owl_prompt(sid, "go-on", "Go on."))
        host._thread.join(15)
        assert [again["artifactId"] for again in _cards(host, sid)] == [card["artifactId"]]
    with closing(_Engine(workspace, monkeypatch, _Model("It is saved."))) as host:
        _goes_on(host, sid, "go-on-again")
        assert [again["artifactId"] for again in _cards(host, sid)] == [card["artifactId"]]


@pytest.mark.parametrize("change", ["deleted", "changed"])
def test_a_file_that_is_no_longer_the_saved_one_gets_no_card(
    workspace, monkeypatch, tmp_path, change
):
    sid, card, path = _ended_after_saving(workspace, monkeypatch, tmp_path, TEXT)
    if change == "deleted":
        path.unlink()
    else:
        path.write_bytes(b"x" * card["sizeBytes"])
    with closing(_Engine(workspace, monkeypatch, _Model("Hello."))) as host:
        _goes_on(host, sid)
        assert _cards(host, sid) == []


def test_a_card_that_went_out_before_the_app_closed_is_not_sent_again(workspace, monkeypatch):
    with closing(_Engine(workspace, monkeypatch, _FileModel([TEXT], "Done."))) as host:
        sid, _ = _open(host)
        host.call("session/prompt", _owl_prompt(sid, "make", "Make the file."))
        assert len(_cards(host, sid)) == 1
    with closing(_Engine(workspace, monkeypatch, _Model("Hello."))) as host:
        _goes_on(host, sid)
        assert _cards(host, sid) == []


def test_a_file_saved_while_the_app_closes_is_handed_over_after_the_next_start(
    workspace, monkeypatch
):
    running: list[_Engine] = []

    class _Closing(_FileModel):
        def chat(self, *, messages, **kwargs):
            answer = super().chat(messages=messages, **kwargs)
            if not answer.tool_calls:
                running[0]._to_agent.close()
                assert running[0].agent._closed.wait(10)
                return LLMResponse(content="", tool_calls=[], raw={})
            return answer

    with closing(_Engine(workspace, monkeypatch, _Closing([TEXT], "Done."))) as host:
        running.append(host)
        sid, _ = _open(host)
        host.request("session/prompt", _owl_prompt(sid, "make", "Make the file."))
        host._thread.join(15)
    saved = list((Path(os.environ["ALYSIS_DATA_DIR"]) / "owl-outputs").rglob("list.txt"))
    assert len(saved) == 1
    with closing(_Engine(workspace, monkeypatch, _Model("It is saved."))) as host:
        _goes_on(host, sid)
        assert [card["name"] for card in _cards(host, sid)] == ["list.txt"]


def _goes_on_with(host, sid, turn, kept):
    _load(host, sid)
    prompt = _owl_prompt(sid, turn, "Go on.")
    prompt["_meta"]["alysis"]["owlFilesKept"] = kept
    host.call("session/prompt", prompt)


@pytest.mark.parametrize("kept", [False, True], ids=["lost", "kept"])
def test_a_card_counts_as_arrived_only_when_the_host_kept_it(workspace, monkeypatch, kept):
    """The turn ended here, and the host was closing by then: only the host knows if it has it."""
    with closing(_Engine(workspace, monkeypatch, _FileModel([TEXT], "Done."))) as host:
        sid, _ = _open(host)
        prompt = _owl_prompt(sid, "make", "Make the file.")
        prompt["_meta"]["alysis"]["owlFilesKept"] = []
        host.call("session/prompt", prompt)
        (card,) = _cards(host, sid)
        assert _owl_events(host, sid)[-1]["type"] == "turn.done"
    model = _Model("It is saved.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        _goes_on_with(host, sid, "go-on", [card["artifactId"]] if kept else [])
        assert [again["artifactId"] for again in _cards(host, sid)] == (
            [] if kept else [card["artifactId"]]
        )
        assert ("Don't make them again." in str(model.requests[-1])) is not kept
        host.call("session/prompt", _owl_prompt(sid, "later", "Thanks."))
        assert len(_cards(host, sid)) == (0 if kept else 1)
    with closing(_Engine(workspace, monkeypatch, _Model("Hello."))) as host:
        _goes_on_with(host, sid, "another-day", [card["artifactId"]])
        assert _cards(host, sid) == []
