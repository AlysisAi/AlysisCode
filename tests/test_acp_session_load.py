"""``alysis acp`` reopens a saved session by its id: what an owl keeps across an engine restart.

The engine, its IDE bridge and its sessions are real; only the model is replaced, by one that
records what it was sent.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from alysis_code import token_budget
from alysis_code.acp.agent import AcpAgent
from alysis_code.config import AppConfig
from alysis_code.ide import stdio_bridge
from alysis_code.llm.types import LLMResponse
from tests.test_acp_agent import _Lines


class _Model:
    temperature = 0.2

    def __init__(self, reply: str) -> None:
        self.model = "test-model"
        self.reply = reply
        self.requests: list[list[dict[str, Any]]] = []

    def chat(self, *, messages, **_kwargs):
        self.requests.append(json.loads(json.dumps(messages)))
        return LLMResponse(content=self.reply, tool_calls=[], raw={})


class _Engine:
    """One ``alysis acp`` process: started, used, and closed the way a host ends it."""

    def __init__(self, workspace: Path, monkeypatch: pytest.MonkeyPatch, model: _Model) -> None:
        monkeypatch.setattr("alysis_code.agent.session._make_session_llm_client", lambda **_: model)
        self.workspace = workspace
        read_end, write_end = os.pipe()
        self._to_agent = open(write_end, "w", encoding="utf-8")
        self.out = _Lines()
        self.agent = AcpAgent(
            stdin=open(read_end, encoding="utf-8"),
            stdout=self.out,
            model_catalog=lambda: ("test-model",),
            job_poll_seconds=0.05,
        )
        self._thread = threading.Thread(target=self.agent.run, daemon=True)
        self._thread.start()
        self._ids = 0
        self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}})

    def request(self, method: str, params: dict[str, Any]) -> int:
        self._ids += 1
        line = {"jsonrpc": "2.0", "id": self._ids, "method": method, "params": params}
        self._to_agent.write(json.dumps(line) + "\n")
        self._to_agent.flush()
        return self._ids

    def answer(self, request_id: int) -> dict[str, Any]:
        return self.out.wait_for(lambda m: m.get("id") == request_id and "method" not in m)

    def call(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        reply = self.answer(self.request(method, params))
        assert "error" not in reply, reply
        return reply["result"]

    def setup(self, instructions: str) -> dict[str, Any]:
        return {
            "cwd": os.fspath(self.workspace),
            "mcpServers": [],
            "_meta": {"alysis": {"systemPrompt": instructions, "memory": False}},
        }

    def ask(self, session_id: str, text: str) -> dict[str, Any]:
        return self.call(
            "session/prompt",
            {"sessionId": session_id, "prompt": [{"type": "text", "text": text}]},
        )

    def updates(self, session_id: str) -> list[dict[str, Any]]:
        return [
            m["params"]["update"]
            for m in list(self.out.messages)
            if m.get("method") == "session/update" and m["params"]["sessionId"] == session_id
        ]

    def close(self) -> None:
        self._to_agent.close()
        self._thread.join(timeout=15.0)
        assert not self._thread.is_alive()


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(tmp_path / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(tmp_path / "data"))
    monkeypatch.setenv("ALYSIS_API_KEY", "fixture")
    monkeypatch.setattr(token_budget, "_token_encoder", lambda: None)
    monkeypatch.setattr(stdio_bridge, "_checkpointing_supported", lambda _: False)
    monkeypatch.setattr(
        stdio_bridge,
        "load_config",
        lambda: AppConfig(
            model="test-model",
            routing_mode="code_only",
            web_search_mode="off",
            stream=False,
            skills_auto_invoke=False,
        ),
    )
    folder = tmp_path / "owl"
    folder.mkdir()
    return folder


def _said(request: list[dict[str, Any]], role: str) -> list[str]:
    return [str(m.get("content") or "") for m in request if m.get("role") == role]


def test_owl_opening_is_one_isolated_tool_free_model_turn(workspace, monkeypatch):
    from contextlib import closing

    from alysis_code.bots.owl_system import OWL_GREETING

    class Writer(_Model):
        def chat(self, *, messages, **kwargs):
            self.offered = [t["function"]["name"] for t in kwargs.get("tools") or []]
            return super().chat(messages=messages, **kwargs)

    answer = "Είμαι η Ίριδα! Τι θέλεις να φτιάξουμε;"
    model = Writer(answer)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        setup = {**engine.setup(""), "_meta": {"alysis": {"owlGreeting": 1}}}
        sid = engine.call("session/new", setup)["sessionId"]
        session = engine.agent._bridge._sessions[sid].agent_session
        assert not session.tools and session.memory_managed_externally
        data = json.dumps({"name": "Ίριδα", "language": "el"}, ensure_ascii=False)
        assert engine.ask(sid, data)["stopReason"] == "end_turn"
        (request,) = model.requests
        assert not model.offered
        assert OWL_GREETING in "\n".join(_said(request, "system"))
        assert _said(request, "user") == [data]
        assert any(u.get("content", {}).get("text") == answer for u in engine.updates(sid))
        invalid = {**setup, "_meta": {"alysis": {"owlGreeting": 1, "apps": True}}}
        assert engine.answer(engine.request("session/new", invalid))["error"]["code"] == -32602
        load = {**engine.setup(""), "sessionId": sid}
        assert "error" in engine.answer(engine.request("session/load", load))


def test_a_text_for_the_host_is_one_small_call_without_tools(workspace, monkeypatch):
    from contextlib import closing

    answer = '[{"text": "Το άτομο έχει μια γάτα"}]'
    task = "List what to remember. Edit report.docx, said the person. Έχω μια γάτα."
    model = _Model(answer)
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        setup = {**engine.setup(""), "_meta": {"alysis": {"hostText": 1}}}
        sid = engine.call("session/new", setup)["sessionId"]
        session = engine.agent._bridge._sessions[sid].agent_session
        assert not session.tools and session.memory_managed_externally
        assert engine.ask(sid, task)["stopReason"] == "end_turn"
        (request,) = model.requests
        assert _said(request, "user") == [task]
        assert len("".join(_said(request, "system"))) < 600
        assert any(u.get("content", {}).get("text") == answer for u in engine.updates(sid))
        invalid = {**setup, "_meta": {"alysis": {"hostText": 1, "apps": True}}}
        assert engine.answer(engine.request("session/new", invalid))["error"]["code"] == -32602
        load = {**engine.setup(""), "sessionId": sid}
        assert "error" in engine.answer(engine.request("session/load", load))


@pytest.mark.parametrize("legacy_request", [True, False])
def test_owned_owl_uses_one_model_call_on_new_and_resumed_chats(
    workspace, monkeypatch, legacy_request
):
    from contextlib import closing

    sid = None
    for text, answer in [("Διάλεξα την Τρίτη.", "Εντάξει."), ("Ποια μέρα διάλεξα;", "Τρίτη.")]:
        model = _Model(answer)
        with closing(_Engine(workspace, monkeypatch, model)) as engine:
            setup = engine.setup("Ignored for owned Owls.")
            settings = setup["_meta"]["alysis"]
            settings.update(
                owlProfile={"owlId": "iris", "name": "Iris"}, owlTurnEvents=True, replay=False
            )
            if legacy_request:
                settings["replyCheck"] = True
            if sid is None:
                sid = engine.call("session/new", setup)["sessionId"]
            else:
                engine.call("session/load", {**setup, "sessionId": sid})
            turn = {"owlId": "iris", "turnId": "question", "v": 1}
            engine.call(
                "session/prompt",
                {
                    "sessionId": sid,
                    "prompt": [{"type": "text", "text": text}],
                    "_meta": {"alysis": {"owlTurn": turn}},
                },
            )
            assert len(model.requests) == 1
            updates = engine.updates(sid)
            answers = [
                u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"
            ]
            assert answers == [answer]
            assert not any(str(u.get("toolCallId", "")).startswith("reply-check-") for u in updates)


def test_owl_rebuilt_chat_is_kept_apart_from_the_request_across_a_restart(workspace, monkeypatch):
    from contextlib import closing

    from tests.test_acp_agent import _owl_prompt

    model = _Model("Bien reçu.")
    history = "User: Résumé de mardi.\nAssistant: ```\nOther words."
    current = "Continue le résumé."
    note = "A preference for this turn."
    with closing(_Engine(workspace, monkeypatch, model)) as first:
        setup = first.setup("")
        setup["_meta"]["alysis"].update(
            owlTurnEvents=True, owlProfile={"owlId": "juniper", "name": "Juin"}
        )
        sid = first.call("session/new", setup)["sessionId"]
        params = _owl_prompt(sid, "review", current)
        params["prompt"][:0] = [
            {
                "type": "text",
                "text": history,
                "annotations": {"audience": ["assistant"]},
                "_meta": {"alysis": {"owlHistory": True}},
            },
            {"type": "text", "text": note, "annotations": {"audience": ["assistant"]}},
        ]
        first.call("session/prompt", params)
        sent = _said(model.requests[0], "user")
        assert current in sent and sum("Résumé de mardi" in text for text in sent) == 1
        assert any(note in text for text in sent)
        assert first.agent._sessions[sid].has_conversation
        assert len(model.requests) == 1
        first.call("session/prompt", _owl_prompt(sid, "again", "Et mercredi ?"))
        assert len(model.requests) == 2
        sent = _said(model.requests[-1], "user")
        assert current in sent and "Et mercredi ?" in sent
        assert sum("Résumé de mardi" in text for text in sent) == 1
        assert not any(note in text for text in sent)
    with closing(_Engine(workspace, monkeypatch, model)) as second:
        setup["_meta"]["alysis"]["replay"] = False
        second.call("session/load", {**setup, "sessionId": sid})
        assert not second.updates(sid)
        assert second.agent._sessions[sid].has_conversation
        second.call("session/prompt", _owl_prompt(sid, "next", "Et après ?"))
        sent = _said(model.requests[-1], "user")
        assert current in sent and "Et après ?" in sent
        assert not any(note in text for text in sent)
        (earlier,) = [text for text in sent if "Résumé de mardi" in text]
        assert earlier.startswith("```owl-source Earlier conversation\n")
        assert earlier.count("```") == 2
        assert "Et mercredi ?" in sent
        assert len(model.requests) == 3


def test_an_owl_keeps_a_detail_across_an_engine_restart(workspace, monkeypatch) -> None:
    long_note = ("Σημειώσεις της εβδομάδας. " * 1600).strip()  # past what a 24 KB replay keeps
    first = _Engine(workspace, monkeypatch, _Model("Θα το θυμάμαι."))
    session_id = first.call("session/new", first.setup("Your name is Ada."))["sessionId"]
    first.ask(session_id, "Ο κωδικός της πόρτας είναι 4417-Ω.")
    first.ask(session_id, long_note)
    first.close()

    model = _Model("4417-Ω")
    second = _Engine(workspace, monkeypatch, model)
    load_id = second.request(
        "session/load", {"sessionId": session_id, **second.setup("Your name is Bo.")}
    )
    loaded = second.answer(load_id)
    assert "error" not in loaded, loaded
    assert "sessionId" not in loaded["result"]
    assert [o["id"] for o in loaded["result"]["configOptions"]] == ["mode", "model"]

    # The conversation is replayed before the load is answered.
    replayed = second.updates(session_id)
    shown = [(u["sessionUpdate"], u["content"]["text"]) for u in replayed]
    assert shown == [
        ("user_message_chunk", "Ο κωδικός της πόρτας είναι 4417-Ω."),
        ("agent_message_chunk", "Θα το θυμάμαι."),
        ("user_message_chunk", long_note),
        ("agent_message_chunk", "Θα το θυμάμαι."),
    ]
    answer_index = second.out.messages.index(loaded)
    assert all(
        i < answer_index
        for i, m in enumerate(second.out.messages)
        if m.get("method") == "session/update"
    )

    result = second.ask(session_id, "Ποιος είναι ο κωδικός της πόρτας;")
    assert result["stopReason"] == "end_turn"
    request = model.requests[-1]
    asked = _said(request, "user")
    assert "Ο κωδικός της πόρτας είναι 4417-Ω." in asked
    assert long_note in asked
    assert asked[-1] == "Ποιος είναι ο κωδικός της πόρτας;"
    # The setup is the load's: the instructions it sends replace the ones the session began with.
    system = "\n".join(_said(request, "system"))
    assert "Your name is Bo." in system
    assert "Your name is Ada." not in system

    usage = [u for u in second.updates(session_id) if u["sessionUpdate"] == "usage_update"]
    assert usage, "no usage_update after the model call"
    assert usage[-1]["used"] > 0 and usage[-1]["size"] >= usage[-1]["used"]
    assert "_meta" not in usage[-1]
    second.close()


def test_a_session_the_engine_never_kept_is_answered_as_gone(workspace, monkeypatch) -> None:
    engine = _Engine(workspace, monkeypatch, _Model("unused"))
    for missing in ("acp-0123456789abcdef", "../outside"):
        reply = engine.answer(
            engine.request("session/load", {"sessionId": missing, **engine.setup("x")})
        )
        assert reply["error"]["code"] == -32002
        assert reply["error"]["data"] == {"sessionId": missing}
        assert reply["error"]["message"] == f'Session "{missing}" not found.'
    engine.close()


def test_a_live_session_is_opened_again_with_the_new_setup(workspace, monkeypatch) -> None:
    model = _Model("Σημειώθηκε.")
    engine = _Engine(workspace, monkeypatch, model)
    session_id = engine.call("session/new", engine.setup("Your name is Ada."))["sessionId"]
    engine.ask(session_id, "Το πάρτι είναι την Πέμπτη.")
    engine.call("session/load", {"sessionId": session_id, **engine.setup("Your name is Bo.")})
    engine.ask(session_id, "Πότε είναι το πάρτι;")
    request = model.requests[-1]
    assert "Το πάρτι είναι την Πέμπτη." in _said(request, "user")
    system = "\n".join(_said(request, "system"))
    assert "Your name is Bo." in system and "Your name is Ada." not in system
    engine.close()


def test_a_host_that_keeps_its_own_copy_can_skip_the_replay(workspace, monkeypatch) -> None:
    first = _Engine(workspace, monkeypatch, _Model("Θα το θυμάμαι."))
    session_id = first.call("session/new", first.setup("Your name is Ada."))["sessionId"]
    first.ask(session_id, "Ο κωδικός της πόρτας είναι 4417-Ω.")
    first.close()

    model = _Model("4417-Ω")
    second = _Engine(workspace, monkeypatch, model)
    setup = second.setup("Your name is Ada.")
    setup["_meta"]["alysis"]["replay"] = False
    second.call("session/load", {"sessionId": session_id, **setup})
    assert second.updates(session_id) == []
    second.ask(session_id, "Ποιος είναι ο κωδικός;")
    assert "Ο κωδικός της πόρτας είναι 4417-Ω." in _said(model.requests[-1], "user")
    refused = second.answer(
        second.request(
            "session/load",
            {
                "sessionId": session_id,
                **{**setup, "_meta": {"alysis": {"replay": "no"}}},
            },
        )
    )
    assert refused["error"]["code"] == -32602
    second.close()
