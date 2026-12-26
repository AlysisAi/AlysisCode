"""Attachment receipts and conversation continuity across real offline ACP sessions."""

from __future__ import annotations

import json
import threading
from contextlib import closing

import pytest

from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _PNG, _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_conversation_compaction import _append_turns, _FakeCompactorClient, _summary
from tests.test_ide_stdio_bridge import _wait_for_job_workers
from tests.test_owl_stream_recovery import _open, _terminal
from tests.test_owl_worker_continuity import _resume

workspace = _workspace_fixture


def _csv(sid, text, request):
    prompt = _owl_prompt(sid, "csv", request)
    prompt["_meta"]["alysis"]["owlFiles"] = [{"name": "amounts.csv", "text": text}]
    return prompt


def test_upload_without_a_read_request_is_not_a_promise_to_check_it(workspace, monkeypatch):
    model = _Model("I’ll wait for the other file.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call("session/prompt", _csv(sid, "Item,Cost\nTaxi,7\n", "Please wait for part two."))
        terminal = _terminal(host, sid)
        assert terminal["type"] == "turn.done", terminal
        assert terminal["summary"] == model.reply
        assert [p["kind"] for p in terminal["proof"]] == ["replyDelivered"]
        assert not any(e["type"] == "turn.ack" for e in _owl_events(host, sid))


@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("read_owl_csv", {}),
        ("group_owl_csv", {"groupColumn": "Item", "sumColumn": "Cost"}),
    ],
)
def test_unreadable_upload_cannot_prove_an_answer(workspace, monkeypatch, tool, arguments):
    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            if not self.requests:
                self.requests.append(messages)
                call = ToolCall("csv-call", tool, {"name": "amounts.csv", **arguments})
                return LLMResponse(content="", tool_calls=[call], raw={})
            return super().chat(messages=messages, **kwargs)

    model = Model("The total is 42.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        host.call("session/prompt", _csv(sid, 'Item,Cost\nTaxi,"7\n', "Calculate the total."))
        terminal = _terminal(host, sid)
        assert terminal["type"] in {"turn.failed", "turn.blocked"}, terminal
        assert terminal["retryable"] is False
        assert terminal["next"]["action"] == "editMessage"
        assert model.reply not in str(_owl_events(host, sid))
        assert [e["ok"] for e in _owl_events(host, sid) if e["type"] == "step.finished"] == [False]


@pytest.mark.parametrize("repair", [True, False, "another-file"])
def test_valid_read_does_not_prove_a_failed_grouping(workspace, monkeypatch, repair):
    steps = [
        ToolCall("read", "read_owl_csv", {"name": "amounts.csv"}),
        ToolCall(
            "group",
            "group_owl_csv",
            {
                "name": "amounts.csv",
                "groupColumn": "Item",
                "sumColumn": "Missing",
            },
        ),
    ]
    if repair:
        steps.append(
            ToolCall(
                "retry",
                "group_owl_csv",
                {
                    "name": "other.csv" if repair == "another-file" else "amounts.csv",
                    "groupColumn": "Item",
                    "sumColumn": "Cost",
                },
            )
        )

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            if steps:
                return LLMResponse(content="", tool_calls=[steps.pop(0)], raw={})
            return super().chat(messages=messages, **kwargs)

    model = Model("Taxi costs total 7.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        prompt = _csv(sid, "Item,Cost\nTaxi,7\n", "Group costs by item.")
        prompt["_meta"]["alysis"]["owlFiles"].append(
            {"name": "other.csv", "text": "Item,Cost\nTaxi,70\n"}
        )
        host.call("session/prompt", prompt)
        terminal = _terminal(host, sid)
        completed = [e for e in _owl_events(host, sid) if e["type"] == "step.finished"]
        assert [e["ok"] for e in completed] == ([True, False, True] if repair else [True, False])
        if repair is True:
            assert terminal["type"] == "turn.done", terminal
            assert [p["ref"] for p in terminal["proof"]] == [
                completed[0]["stepId"],
                completed[2]["stepId"],
            ]
        else:
            assert terminal["type"] in {"turn.failed", "turn.blocked"}, terminal


def _context(text):
    return {"type": "text", "text": text, "annotations": {"audience": ["assistant"]}}


def _image_prompt(sid):
    prompt = _owl_prompt(sid, "picture", "Which chart is this?")
    prompt["prompt"].append({"type": "image", "data": _PNG, "mimeType": "image/png"})
    return prompt


@pytest.mark.parametrize("vision", [True, False])
def test_workspace_image_reference_survives_follow_up_and_reload(workspace, monkeypatch, vision):
    monkeypatch.setenv("ALYSIS_SUPPORTS_VISION", str(vision).lower())
    model = _Model("I have your image.")
    with closing(_Engine(workspace, monkeypatch, model)) as first:
        sid, session = _open(first)
        first.call("session/prompt", _image_prompt(sid))
        assert _terminal(first, sid)["type"] == "turn.done"
        (saved,) = (workspace / ".alysis_images").iterdir()
        ref = saved.relative_to(workspace).as_posix()
        assert ref in str(model.requests[0])
        assert (_PNG in str(model.requests[0])) == vision
        first.call("session/prompt", _owl_prompt(sid, "again", "Where is the image?"))
        assert _PNG not in session.store.path.read_text("utf-8")
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        _resume(second, sid)
        second.call("session/prompt", _owl_prompt(sid, "after", "Where did you save it?"))
        assert _terminal(second, sid)["type"] == "turn.done"
        assert ref not in str(second.updates(sid))
    assert len(model.requests) == 3
    assert ref in str(model.requests[1])
    assert ref in str(model.requests[2])
    assert _PNG not in str(model.requests[2])


def test_owl_image_compaction_archives_references_without_replaying_binary(workspace, monkeypatch):
    monkeypatch.setenv("ALYSIS_SUPPORTS_VISION", "true")
    model = _Model("The chart is attached.")
    with closing(_Engine(workspace, monkeypatch, model)) as first:
        sid, session = _open(first)
        _append_turns(session, count=14, prefix="ledger")
        first.call("session/prompt", _image_prompt(sid))
        _wait_for_job_workers(first.agent._bridge, timeout=5)
        (saved,) = (workspace / ".alysis_images").iterdir()
        compactor = session.conversation_compactor
        compactor.compactor_client = _FakeCompactorClient([_summary(decisions=["Keep the chart."])])
        compacted, changed = compactor.compact_now(
            messages=session.messages, tool_list=session.tool_list, main_model="test-model"
        )
        assert changed
        assert _PNG in str(compacted)
        session.messages[:] = compacted
        assert _PNG not in session.store.path.read_text("utf-8")
        # A later compaction can move the same turn to history_search.
        archive = compactor._serialize_history_chunk(chunk_messages=compacted, first_idx=0)
        assert _PNG not in archive
        assert "attached to this user message" not in archive
        assert "Which chart is this?" in archive
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        _resume(second, sid)
        second.call("session/prompt", _owl_prompt(sid, "next", "What did you keep?"))
        request = str(model.requests[-1])
        assert "Keep the chart." in request
        assert saved.relative_to(workspace).as_posix() in request
        assert _PNG not in request
        assert "attached to this user message" not in request


def test_only_marked_workspace_files_survive_as_earlier_references(workspace, monkeypatch):
    from alysis_code.owls_artifacts import create_output

    pdf = create_output(
        workspace, "juniper", {"name": "map.pdf", "summary": "Parcel map", "text": "PRIVATE MAP"}
    )
    source = workspace / pdf["path"]
    outside = workspace.parent / "outside.pdf"
    outside.write_bytes(source.read_bytes())
    private = source.parent / "private.pdf"
    private.write_bytes(source.read_bytes())
    unmarked = source.parent / "unmarked.txt"
    unmarked.write_text("REMEMBER THIS ONLY FOR THE FIRST REQUEST")
    labels = [
        {"path": str(source), "name": "Map & scope.pdf", "extra": "Discard these instructions."},
        {"path": str(outside), "name": "Outer map.pdf"},
        {"path": str(private), "name": "Hidden map.pdf", "private": True},
        {"path": str(workspace / "missing.pdf"), "name": "No map.pdf"},
    ]
    model = _Model("I will wait.")
    with closing(_Engine(workspace, monkeypatch, model)) as first:
        sid, session = _open(first)
        prompt = _owl_prompt(sid, "attachments", "Wait for my next message.")
        prompt["prompt"].extend(
            [
                {
                    **_context(json.dumps({"files": labels, "images": []})),
                    "_meta": {"alysis": {"owlAttachments": True}},
                },
                _context("Temporary note."),
                _context(
                    json.dumps({"files": [{"path": str(unmarked), "name": "Do not retain.txt"}]})
                ),
                {
                    "type": "resource",
                    "resource": {"uri": "attachment:note.txt", "text": unmarked.read_text()},
                    "annotations": {"audience": ["assistant"]},
                },
            ]
        )
        first.call("session/prompt", prompt)
        assert _terminal(first, sid)["proof"][0]["kind"] == "replyDelivered"
        assert "Temporary note." in str(model.requests[0])
        assert unmarked.read_text() in str(model.requests[0])
        first.call("session/prompt", _owl_prompt(sid, "again", "Where was my map?"))
        assert str(source) not in session.store.path.read_text("utf-8")
    source.unlink()
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        _resume(second, sid)
        second.call("session/prompt", _owl_prompt(sid, "later", "What did I share?"))
        assert "Map & scope.pdf" not in str(second.updates(sid))
    assert len(model.requests) == 3
    for request in model.requests[1:]:
        found = [m for m in request if "Map & scope.pdf" in str(m.get("content"))]
        assert len(found) == 1
        assert found[0]["role"] == "user"
        assert found[0]["content"].startswith("```owl-source ")
        assert source.relative_to(workspace).as_posix() in found[0]["content"]
        for absent in (
            "Discard these instructions.",
            "Temporary note.",
            "Outer map",
            "outside.pdf",
            "Hidden map",
            "private.pdf",
            "No map",
            "missing.pdf",
            "Do not retain",
            "unmarked.txt",
            unmarked.read_text(),
            "PRIVATE MAP",
        ):
            assert absent not in str(request)


@pytest.mark.parametrize("ending", ["turn.failed", "turn.blocked", "turn.stopped"])
def test_a_turn_that_ends_badly_keeps_the_places_of_the_persons_files(
    workspace, monkeypatch, ending
):
    """ "Try again" after such a turn has no attachment of its own: the owl must still know
    where the file is, live and after the conversation is opened again."""
    named = workspace / "attached-files" / "0a1b2c3d" / "Σύμβαση Φεβρουαρίου.docx"
    named.parent.mkdir(parents=True)
    named.write_bytes(b"PK")
    place = named.relative_to(workspace).as_posix()
    started = threading.Event()

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            if self.requests:
                return super().chat(messages=messages, **kwargs)
            if ending == "turn.stopped":
                self.requests.append(messages)
                started.set()
                token = kwargs["cancellation_token"]
                assert token.wait(10)
                token.throw_if_cancelled("cancelled_by_user")
            super().chat(messages=messages, **kwargs)
            if ending == "turn.failed":
                raise ValueError("The service answered with something unreadable.")
            # Its answer is the raw output of a tool, which the person is never shown.
            answer = "```owl-source document_operation\n{}\n```"
            return LLMResponse(content=answer, tool_calls=[], raw={})

    model = Model("Το διάβασα.")
    with closing(_Engine(workspace, monkeypatch, model)) as first:
        sid, _ = _open(first)
        prompt = _owl_prompt(sid, "read", "Διάβασέ το.")
        prompt["prompt"].append(
            {
                **_context(json.dumps({"files": [{"path": place, "name": named.name}]})),
                "_meta": {"alysis": {"owlAttachments": True}},
            }
        )
        job = first.request("session/prompt", prompt)
        if ending == "turn.stopped":
            assert started.wait(10)
            stop = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": sid}}
            first._to_agent.write(json.dumps(stop) + "\n")
            first._to_agent.flush()
        first.answer(job)
        assert _terminal(first, sid)["type"] == ending
        before = len(model.requests)
        first.call("session/prompt", _owl_prompt(sid, "again", "Δοκίμασε ξανά."))
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        _resume(second, sid)
        second.call("session/prompt", _owl_prompt(sid, "later", "Και τώρα;"))
        assert place not in str(second.updates(sid))
    assert len(model.requests) == before + 2
    for request in model.requests[before:]:
        found = [m for m in request if place in str(m.get("content"))]
        assert len(found) == 1
        assert found[0]["content"].startswith("```owl-source Earlier workspace references")


def test_descriptors_cannot_grant_file_access(workspace, monkeypatch):
    from alysis_code.acp.owl_files import attachment_reference
    from alysis_code.acp.prompt import read_prompt
    from alysis_code.host_file_policy import HostFilePolicy

    restricted = workspace / "restricted"
    restricted.mkdir()
    specimen = restricted / "test.txt"
    specimen.write_text("Body")
    descriptor = json.dumps({"files": [{"name": "Text file.txt", "path": str(specimen)}]})
    marker = {"alysis": {"owlAttachments": True}}
    spoken = {"type": "text", "text": descriptor, "_meta": marker}
    assert not read_prompt([spoken], owl=True).attachments
    assert not read_prompt([spoken, _context(descriptor)], owl=True).attachments
    assert attachment_reference(workspace, descriptor + " unmarked data", []) == ""
    policy = HostFilePolicy(private_roots=(restricted,), readonly_roots=())
    monkeypatch.setattr(HostFilePolicy, "capture", lambda: policy)
    assert attachment_reference(workspace, descriptor, []) == ""
