"""Conversation cues after confirmed host actions, using scripted offline ACP turns."""

from __future__ import annotations

from contextlib import closing

import pytest

from alysis_code.agent.owl_team import ASSIGN, CREATE, LIST
from alysis_code.bots.reply_style import ACK_REMINDER
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal
from tests.test_owl_team import PEER, _tool

workspace = _workspace_fixture


def _system(messages):
    return "\n".join(str(m["content"]) for m in messages if m["role"] == "system")


@pytest.mark.parametrize("review", [False, True])
def test_owl_language_preference_is_turn_guidance_without_rewriting(workspace, monkeypatch, review):
    import json

    answer = "“Ακριβώς.”\n請保留引文。"
    preference = "فارسی"

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            result = super().chat(messages=messages, **kwargs)
            if len(self.requests) == 1:
                return result
            if review and len(self.requests) == 2:
                return LLMResponse(
                    content=json.dumps({"decision": "ready", "reason": "OK", "grounding": []}),
                    tool_calls=[],
                    raw={},
                )
            return LLMResponse(content="Changed after review.", tool_calls=[], raw={})

    model = Model(answer)
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, session = _open(host)
        session.cfg.reply_language = preference
        session.reply_check_enabled = review
        request = "请逐字引用这段双语文字。"
        host.call("session/prompt", _owl_prompt(sid, "quote", request))
        assert len(model.requests) == 1 + int(review)
        assert preference in _system(model.requests[0])
        assert _terminal(host, sid)["summary"] == answer
        assert session.messages[-1]["content"] == answer
        assert not any(
            e["type"] == "final_summary_rewrite" for e in session.store.events_snapshot()
        )
        if review:
            reviewer = _system(model.requests[1])
            assert "Write the reason in English" not in reviewer
            assert "preferred_reply_language" in reviewer
            evidence = json.loads(model.requests[1][1]["content"])
            assert evidence["draft_reply"] == answer and evidence["request"] == request
            assert evidence["preferred_reply_language"] == preference
        session.cfg.reply_language = ""
        session.reply_check_enabled = False
        host.call("session/prompt", _owl_prompt(sid, "next", "Συνέχισε."))
        assert preference not in _system(model.requests[-1])


@pytest.mark.parametrize(
    "case, answer, cue",
    [
        ("named", "Νύχταに頼みました。返事はここでお伝えします。", "reply here"),
        ("no_reply", "Le pedí a Νύχτα que lo revisara.", "no reply"),
        ("partial", "Το έστειλα μόνο στη Νύχτα.", "only some"),
        ("pending", "La création attend votre accord.", "awaiting review"),
    ],
)
def test_host_receipts_replace_the_request_for_a_progress_note(
    workspace, monkeypatch, case, answer, cue
):
    other = {"id": "second", "name": "Lune"}
    pending = case == "pending"
    assignment = CREATE if pending else ASSIGN
    receipt = (
        {"kind": "owlCreationPending", "id": "review-id"}
        if pending
        else {"kind": "owlAssigned", "id": PEER["id"], "ids": [PEER["id"]]}
    )
    targets = [PEER["id"], other["id"]] if case == "partial" else [PEER["id"]]
    request = (
        {"name": "Mica", "role": "Relecture", "instructions": "Vérifie le texte."}
        if pending
        else {
            "bot_ids": targets,
            "message": "Revisa mi frase.",
            "done_when": "Entrega únicamente la frase corregida.",
            "reply": "none" if case == "no_reply" else "resume",
        }
    )
    calls = [ToolCall("roster", LIST, {}), ToolCall("team", assignment, request)]

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            reply = super().chat(messages=messages, **kwargs)
            if calls:
                return LLMResponse(content="", tool_calls=[calls.pop(0)], raw={})
            return reply

    model = Model(answer)
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, session = _open(host)
        session.tools.update(
            {
                LIST: _tool(LIST, {"kind": "owlList", "owls": [PEER, other]}),
                assignment: _tool(assignment, receipt),
            }
        )
        prompt = _owl_prompt(sid, "task", "Crée Mica." if pending else "Ζήτησε τη διόρθωση.")
        prompt["_meta"]["alysis"]["personRequest"] = {"owlHostActions": ["agents"]}
        host.call("session/prompt", prompt)
        terminal = _terminal(host, sid)
        assert terminal["summary"] == answer
        assert terminal["outcome"] == ("done" if case == "no_reply" else "waiting")
        assert len(model.requests) == 3
        before, after = _system(model.requests[0]), _system(model.requests[-1])
        assert ACK_REMINDER in before and ACK_REMINDER not in after
        assert cue in after and "For the acknowledgement alone" not in before
        assert ("limits on apps, tools and data" in before) == (not pending)
        if case == "named":
            assert "exact file names and formats" in before
            assert "observable check for each assigned output" in before
            assert "assign the exact content only" in before
            assert "you prepare the file here" in before
            assert "Do not request a workspace write or path just for a download" in before
            assert "Honor explicit project edits" in before
            assert "who prepares the file" in before
            assert "one short sentence" in after and "twelve words or fewer" in after
        else:
            assert "twelve words or fewer" not in after
        assert "Entrega únicamente" not in after
        model.reply = "221"
        host.call("session/prompt", _owl_prompt(sid, "next", "13 × 17"))
        assert len(model.requests) == 4 and _owl_events(host, sid)[-1]["summary"] == "221"
        assert "For the acknowledgement alone" not in _system(model.requests[-1])


@pytest.mark.parametrize("role", ["report", "assignment"])
def test_requested_result_has_no_handoff_or_progress_prefix(workspace, monkeypatch, role):
    model = _Model("Καλή διαδρομή.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        prompt = _owl_prompt(sid, "result", "Return only the requested Greek sentence.")
        prompt["_meta"]["alysis"].update(owlCoordination=role)
        prompt["prompt"].append(
            {
                "type": "text",
                "text": "Résumé de la tâche. Καλή διαδρομή.",
                "annotations": {"audience": ["assistant"]},
            }
        )
        host.call("session/prompt", prompt)
        assert _terminal(host, sid)["summary"] == model.reply
        assert [e["text"] for e in _owl_events(host, sid) if e["type"] == "message.delta"] == [
            model.reply
        ]
        assert len(model.requests) == 1
        instructions = _system(model.requests[0])
        assert ACK_REMINDER not in instructions
        assert "return just the requested content" in instructions
        assert "reuse a matching verified attachment" in instructions
        assert "assign the exact content only" not in instructions


def test_assigned_workspace_edit_requires_verifying_the_requested_path(workspace, monkeypatch):
    model = _Model("I couldn't verify the change in the project.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        sid, _ = _open(host)
        prompt = _owl_prompt(sid, "edit", "Create notes.txt in your work folder. No download.")
        prompt["_meta"]["alysis"].update(owlCoordination="assignment")
        host.call("session/prompt", prompt)
        instructions = _system(model.requests[0])
        assert "workspace tools at the requested path" in instructions
        assert "only with the required permissions and approvals" in instructions
        assert "Verify the change there and confirm the location" in instructions
        assert "A file card cannot replace that edit" in instructions
        assert "make_owl_file when a new attachment is needed" in instructions
        assert "For file deliverables, use make_owl_file" not in instructions
        assert _terminal(host, sid)["summary"] == model.reply
        assert not any(e["type"] == "artifact.created" for e in _owl_events(host, sid))
