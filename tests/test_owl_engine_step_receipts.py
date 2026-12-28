"""What the Engine's own tools did is known, so a right answer about it is shown.

Real ACP, session, file and document tools. Only the model is simulated.
"""

from __future__ import annotations

import json
import time
from contextlib import closing

import pytest

from alysis_code.agent.tools_assembly import builtin_tool_def
from alysis_code.person_request import engine_step_receipt
from alysis_code.tools.registry import iter_builtin_tool_metadata
from tests.test_acp_agent import _decide, _owl_events, _owl_prompt
from tests.test_acp_owl_reload import setup
from tests.test_acp_session_load import _Engine
from tests.test_acp_session_load import workspace as workspace
from tests.test_owl_declined_steps import _Owl, _texts

CATEGORIES = {tool.name: set(tool.categories) for tool in iter_builtin_tool_metadata()}
SPECS = {
    "docx": {
        "title": "Φακές",
        "blocks": [{"kind": "paragraph", "text": "50 λεπτά συνολικά."}],
    },
    "xlsx": {"sheets": [{"name": "预算", "rows": [["租金", 800], ["合计", {"formula": "=B1"}]]}]},
}
READY = ("capability_status", {})
_CREATE = {"action": "create", "format": "docx", "spec": "λείπει.json", "output": "a.docx"}
NO_SPEC = ("document_operation", _CREATE)
OUTSIDE = ("document_operation", {**_CREATE, "spec": "/tmp/spec.json"})


def _run(engine, ask: str):
    """Send one request, allow what it asks, and return its events."""
    sid = engine.call("session/new", setup(engine))["sessionId"]
    engine.call("session/set_mode", {"sessionId": sid, "modeId": "auto"})
    params = _owl_prompt(sid, "turn", ask)
    params["_meta"]["alysis"]["owlTurn"]["decisionCards"] = 1
    request = engine.request("session/prompt", params)
    allowed: set = set()
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        for event in _owl_events(engine, sid):
            if event["type"] == "approval.requested" and event["approvalId"] not in allowed:
                allowed.add(event["approvalId"])
                _decide(engine, sid, "turn", event, "allowOnce")
        for message in list(engine.out.messages):
            if message.get("id") == request and "method" not in message:
                assert "error" not in message, message
                return _owl_events(engine, sid)
        time.sleep(0.02)
    raise AssertionError("The turn did not end.")


@pytest.fixture(autouse=True)
def no_sandbox(monkeypatch):
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")


@pytest.mark.parametrize(
    ("ask", "answer"),
    [
        ("Ποια αρχεία μπορείς να φτιάξεις;", "Έγγραφα Word, λογιστικά φύλλα και PDF."),
        ("Which files can you make?", "Word documents, spreadsheets and PDFs."),
    ],
)
def test_a_step_that_only_looks_leaves_nothing_to_verify(workspace, monkeypatch, ask, answer):
    with closing(_Engine(workspace, monkeypatch, _Owl([READY], answer))) as engine:
        events = _run(engine, ask)
    assert _texts(events) == [answer]
    assert events[-1]["type"] == "turn.done"


@pytest.mark.parametrize("kind", ["docx", "xlsx"])
def test_the_answer_about_a_document_the_owl_made_is_shown(workspace, monkeypatch, kind):
    answer = {"docx": "Η συνταγή θέλει περίπου 50 λεπτά.", "xlsx": "合计是 800。"}[kind]
    owl = _Owl(
        [READY],
        [("fs_write", {"path": "spec.json", "content": json.dumps(SPECS[kind])})],
        [
            (
                "document_operation",
                {"action": "create", "format": kind, "spec": "spec.json", "output": f"a.{kind}"},
            )
        ],
        [("artifact_check", {"path": f"a.{kind}"})],
        answer,
    )
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events = _run(engine, "Φτιάξε το αρχείο.")
    assert (workspace / f"a.{kind}").stat().st_size
    assert _texts(events) == [answer]
    assert events[-1]["type"] == "turn.done"


def test_a_document_that_was_not_written_is_not_reported_as_done(workspace, monkeypatch):
    answer = "Το έγγραφο είναι έτοιμο."
    owl = _Owl([NO_SPEC], *[answer] * 5)
    owl.claims = {answer}
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events = _run(engine, "Φτιάξε το αρχείο.")
    assert not (workspace / "a.docx").exists()
    # The Engine wrote nothing and says so, and the answer is read against that.
    assert [(step["tool"], step["state"], step["files"]) for step in owl.checked[0]] == [
        ("document_operation", "files_not_changed", ["a.docx"])
    ]
    assert events[-1]["type"] in {"turn.failed", "turn.blocked"}
    assert answer not in _texts(events)


@pytest.mark.parametrize("call", [NO_SPEC, OUTSIDE], ids=["no spec", "outside"])
def test_the_answer_after_a_document_that_was_not_written_is_shown(workspace, monkeypatch, call):
    answer = "Das Dokument konnte ich nicht erstellen."
    with closing(_Engine(workspace, monkeypatch, _Owl([call], answer))) as engine:
        events = _run(engine, "Erstelle das Dokument.")
    assert _texts(events) == [answer]
    assert events[-1]["type"] == "turn.done"


@pytest.mark.parametrize("call", [NO_SPEC, OUTSIDE], ids=["no spec", "outside"])
def test_a_file_made_after_a_refused_document_step_is_not_called_missing(
    workspace, monkeypatch, call
):
    answer = "I made the invitation."
    spec = {"name": "Einladung.docx", "summary": "Einladung", "text": "# Μαρία\n\n19:00"}
    owl = _Owl([call], [("make_owl_file", spec)], answer)
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events = _run(engine, "Make a Word invitation.")
    assert [e["name"] for e in events if e["type"] == "artifact.created"] == ["Einladung.docx"]
    assert events[-1]["type"] == "turn.done", events[-1]
    assert events[-1]["summary"] == answer


def test_a_document_step_that_broke_off_while_writing_stays_unknown(workspace, monkeypatch):
    from alysis_code.office import operations

    def broke_off(root, arguments, **_guards):
        (root / arguments["output"]).write_bytes(b"half")
        raise OSError("disk")

    monkeypatch.setattr(operations, "run_operation", broke_off)
    with closing(_Engine(workspace, monkeypatch, _Owl([NO_SPEC], "Δεν τα κατάφερα."))) as engine:
        events = _run(engine, "Φτιάξε το αρχείο.")
    assert events[-1]["type"] == "turn.blocked"
    assert events[-1]["copy"]["body"]["key"].endswith("ncertain")


@pytest.mark.parametrize("looked", [False, True])
def test_an_owl_can_say_that_it_has_no_tool_for_pictures(workspace, monkeypatch, looked):
    answer = "Bilder kann ich hier nicht malen. Soll ich dir eins beschreiben?"
    steps = [[READY]] if looked else []
    owl = _Owl(*steps, [("image_generate", {"prompt": "eine Eule"})], answer, answer)
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events = _run(engine, "Mal mir eine Eule.")
    assert _texts(events) == [answer]
    assert events[-1]["type"] == "turn.done"
    assert [e["ok"] for e in events if e["type"] == "step.finished"][-1] is False


@pytest.mark.parametrize("name", sorted(CATEGORIES))
def test_every_tool_declared_to_only_read_is_an_observation(name):
    tool = builtin_tool_def(name, run=lambda _args: {})
    categories = CATEGORIES[name]
    reads = "read" in categories and not categories & {"write", "verify", "verification"}
    receipt = engine_step_receipt(name, tool.metadata, {})
    assert receipt == ({"kind": "read"} if reads or name == "artifact_check" else None)
    # Another server's tool of the same name attests to nothing.
    assert engine_step_receipt(name, {**tool.metadata, "tool_type": "mcp"}, {}) is None
