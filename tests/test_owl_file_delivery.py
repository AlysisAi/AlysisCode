"""Verify user-facing files, cards and delivery through an offline ACP conversation."""

from __future__ import annotations

import hashlib
import os
from contextlib import closing
from pathlib import Path

import pytest

from alysis_code.acp.owl_files import CREATE_TOOL
from alysis_code.bots.reply_style import ACK_REMINDER
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture


class _FileModel(_Model):
    def __init__(self, outputs, reply, *, preamble=""):
        super().__init__(reply)
        self.preamble = preamble
        self.calls = [ToolCall(f"save-{i}", CREATE_TOOL, item) for i, item in enumerate(outputs)]

    def chat(self, *, messages, **kwargs):
        answer = super().chat(messages=messages, **kwargs)
        if self.calls:
            return LLMResponse(content=self.preamble, tool_calls=[self.calls.pop(0)], raw={})
        return answer


@pytest.mark.parametrize("name", ["worker.py", "read_file.py", "web_search.py"])
def test_delivered_code_filename_preserves_extension_and_identity(workspace, monkeypatch, name):
    code = "def greet():\n    return 'hola'\n"
    model = _FileModel([{"name": name, "text": code, "summary": "Saludo"}], "Archivo adjunto.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call("session/prompt", _owl_prompt(sid, "code", f"Crea {name} con un saludo."))
        terminal = _terminal(host, sid)
        (card,) = [e for e in _owl_events(host, sid) if e["type"] == "artifact.created"]
        path = Path(os.environ["ALYSIS_DATA_DIR"]) / "owl-outputs" / card["path"]
        assert path.read_bytes() == code.encode()
        assert card["artifactId"].endswith(hashlib.sha256(code.encode()).hexdigest())
        assert path.name == name
        assert card["name"] == path.name
        assert terminal["proof"] == [{"kind": "file", "ref": card["artifactId"]}]


def test_repeated_delivery_does_not_save_a_second_copy_or_lose_the_next_format(
    workspace, monkeypatch
):
    first = {"name": "list.txt", "text": "Bags", "summary": "List"}
    second = {"name": "list.json", "text": '["Bags"]', "summary": "List"}
    model = _FileModel([first, first, second], "Both formats are attached.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call(
            "session/prompt", _owl_prompt(sid, "save-duplicates", "Save my list as text and JSON.")
        )
        terminal = _terminal(host, sid)
        events = _owl_events(host, sid)
        files = [e for e in events if e["type"] == "artifact.created"]
        assert [f["name"] for f in files] == ["list.txt", "list.json"]
        assert [p["ref"] for p in terminal["proof"]] == [f["artifactId"] for f in files]
        assert [e["text"] for e in events if e["type"] == "message.delta"] == [model.reply]
        folder = Path(os.environ["ALYSIS_DATA_DIR"]) / "owl-outputs"
        assert sorted(f.name for f in folder.rglob("*") if f.is_file()) == ["list.json", "list.txt"]


def test_corrected_output_clears_the_matching_failure(workspace, monkeypatch):
    file = {"name": "worker.py", "text": "print(42)", "summary": "Answer"}
    model = _FileModel([{**file, "text": ""}, file], "Attached.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call("session/prompt", _owl_prompt(sid, "retry", "Write worker.py to print 42."))
        terminal = _terminal(host, sid)
        (card,) = [e for e in _owl_events(host, sid) if e["type"] == "artifact.created"]
        assert terminal["type"] == "turn.done"
        assert terminal["proof"] == [{"kind": "file", "ref": card["artifactId"]}]


def test_failed_format_keeps_the_other_file_and_rejects_a_false_success(workspace, monkeypatch):
    first = {"name": "list.txt", "text": "Bags", "summary": "List"}
    second = {"name": "list.json", "text": '["Bags", NaN]', "summary": "List"}
    model = _FileModel([first, second], "Both formats are attached.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call(
            "session/prompt", _owl_prompt(sid, "save-partial", "Save my list as text and JSON.")
        )
        terminal = _terminal(host, sid)
        events = _owl_events(host, sid)
        assert [e["name"] for e in events if e["type"] == "artifact.created"] == ["list.txt"]
        assert terminal["type"] == "turn.failed" and not terminal["retryable"]
        assert "list.json" in terminal["reason"]
        assert model.reply not in repr(events)


def test_file_card_does_not_repeat_the_opening_or_override_requested_output(workspace, monkeypatch):
    file = {"name": "sum.txt", "text": "7", "summary": "Άθροισμα"}
    model = _FileModel([file], "7", preamble="Αποθηκεύω το άθροισμα.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call(
            "session/prompt",
            _owl_prompt(sid, "sum", "Γράψε το άθροισμα 3+4 στο sum.txt και εδώ μόνο τον αριθμό."),
        )
        assert _terminal(host, sid)["summary"] == "7"
        events = _owl_events(host, sid)
        assert not any(e["type"] == "turn.ack" for e in events)
        assert [e["text"] for e in events if e["type"] == "message.delta"] == ["7"]
        assert len(model.requests) == 2
        instructions = " ".join(
            str(m["content"]) for m in model.requests[-1] if m["role"] == "system"
        )
        assert "link the finished file" not in instructions
        assert ACK_REMINDER not in instructions


def test_reporting_owl_attaches_the_reply_without_a_workspace_edit(workspace, monkeypatch):
    line = "Doors open at eight."
    output = {"name": "notice.txt", "text": line, "summary": "Opening time"}
    model = _FileModel([output], line)
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        prompt = _owl_prompt(sid, "returned", "Attach the edited line as notice.txt and show it.")
        prompt["_meta"]["alysis"].update(owlCoordination="report")
        prompt["prompt"].append(
            {"type": "text", "text": line, "annotations": {"audience": ["assistant"]}}
        )
        host.call("session/prompt", prompt)
        terminal = _terminal(host, sid)
        events = _owl_events(host, sid)
        (card,) = [e for e in events if e["type"] == "artifact.created"]
        path = Path(os.environ["ALYSIS_DATA_DIR"]) / "owl-outputs" / card["path"]
        assert card["name"] == output["name"] and path.read_bytes() == line.encode()
        assert terminal["proof"] == [{"kind": "file", "ref": card["artifactId"]}]
        assert [e["text"] for e in events if e["type"] == "message.delta"] == [line]
        assert not any(e["type"] == "approval.requested" for e in events)
        assert not (workspace / output["name"]).exists()


def test_fresh_request_can_save_another_copy(workspace, monkeypatch):
    file = {"name": "map.json", "text": '["NaN"]', "summary": "Map"}
    model = _FileModel([file], "Attached.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call("session/prompt", _owl_prompt(sid, "first", "Save my JSON list."))
        model.calls.append(ToolCall("again", CREATE_TOOL, file))
        host.call("session/prompt", _owl_prompt(sid, "second", "Save another copy."))
        files = [e for e in _owl_events(host, sid) if e["type"] == "artifact.created"]
        assert [f["name"] for f in files] == ["map.json", "map-2.json"]


def test_diagnostic_example_does_not_break_the_attachment_event(workspace, monkeypatch):
    sample = "Example\nTraceback (most recent call last):\nThe requested example."
    output = {"name": "example.txt", "text": sample, "summary": "Example"}
    model = _FileModel([output], "Attached.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call(
            "session/prompt", _owl_prompt(sid, "save-diagnostic", "Save my diagnostic example.")
        )
        (card,) = [e for e in _owl_events(host, sid) if e["type"] == "artifact.created"]
        path = Path(os.environ["ALYSIS_DATA_DIR"]) / "owl-outputs" / card["path"]
        assert path.read_text() == sample
        assert not card.get("preview", {}).get("text")
        assert _terminal(host, sid)["proof"] == [{"kind": "file", "ref": card["artifactId"]}]


def test_requested_function_and_its_file_can_be_delivered_together(workspace, monkeypatch):
    snippet = 'def fare():\n    return {"bus": 2, "train": 5}\n'
    file = {"name": "fare.py", "text": snippet, "summary": "Τιμές"}
    model = _FileModel([file], f"```python\n{snippet}```")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call(
            "session/prompt",
            _owl_prompt(sid, "snippet", "Γράψε συνάρτηση τιμών σε Python και στο fare.py και εδώ."),
        )
        assert _terminal(host, sid)["summary"] == model.reply
        events = _owl_events(host, sid)
        assert [e["text"] for e in events if e["type"] == "message.delta"] == [model.reply]
