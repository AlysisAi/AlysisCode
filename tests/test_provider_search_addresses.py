"""Pages found by the model provider's own web search can be opened later in the chat."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_agent_loop_one_shot_follow_through import _ScriptedClient

import alysis_code.agent_loop as agent_loop
from alysis_code.agent_loop import create_session
from alysis_code.config import AppConfig
from alysis_code.llm.anthropic_messages import _anthropic_provider_metadata
from alysis_code.llm.gemini_generate_content import _gemini_provider_metadata
from alysis_code.llm.openai_responses import _responses_provider_metadata
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.session_store import read_session_events

FOUND = "https://ejemplo.example.org/precios/2026"
WRITTEN = "https://ejemplo.example.org.invented.example/precios"
ANSWER = f"El precio es 12 €. Más en {WRITTEN}"


def _responses() -> Any:
    citation = {"type": "url_citation", "url": FOUND, "title": "Precios"}
    text = {"type": "output_text", "text": ANSWER, "annotations": [citation]}
    return _responses_provider_metadata(
        {
            "id": "resp_1",
            "output": [
                {"type": "web_search_call", "id": "ws_1", "action": {"query": "precio 2026"}},
                {"type": "message", "id": "msg_1", "role": "assistant", "content": [text]},
            ],
        }
    )


def _anthropic() -> Any:
    found = {"type": "web_search_result", "url": FOUND, "title": "Precios"}
    return _anthropic_provider_metadata(
        {
            "id": "msg_1",
            "content": [
                {"type": "server_tool_use", "name": "web_search", "input": {"query": "precio"}},
                {"type": "web_search_tool_result", "content": [found]},
                {"type": "text", "text": ANSWER},
            ],
        }
    )


def _gemini() -> Any:
    candidate = {
        "content": {"role": "model", "parts": [{"text": ANSWER}]},
        "groundingMetadata": {"groundingChunks": [{"web": {"uri": FOUND, "title": "Precios"}}]},
    }
    return _gemini_provider_metadata({"candidates": [candidate]}, candidate)


def _session(tmp_path: Path, sessions: Path) -> Any:
    return create_session(
        cfg=AppConfig(
            model="test-model", routing_mode="code_only", stream=False, web_search_mode="off"
        ),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=4,
        no_log=False,
        api_key_override="test-key",
        session_log_dir_override=sessions,
        session_id_override="provider-search",
    )


@pytest.mark.parametrize("metadata", [_responses, _anthropic, _gemini])
def test_a_page_the_providers_search_found_opens_in_a_later_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, metadata: Any
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(
        agent_loop, "web_fetch", lambda **args: opened.append(args["url"]) or {"content": "12 €"}
    )
    project, sessions = tmp_path / "project", tmp_path / "sessions"
    project.mkdir()
    session = _session(project, sessions)
    try:
        session.client = _ScriptedClient(
            [LLMResponse(ANSWER, [], {}, provider_metadata=metadata())]
        )
        assert session.run_turn("¿Cuánto cuesta en 2026?") == 0
        calls = [
            ToolCall(id=f"call-{n}", name="web_fetch", arguments={"url": url})
            for n, url in enumerate((FOUND, WRITTEN))
        ]
        session.client = _ScriptedClient(
            [LLMResponse("", calls, {}), LLMResponse("Sigue siendo 12 €.", [], {})]
        )
        assert session.run_turn("Explícamelo con más detalle.") == 0
        found = session.store.resolve_web_fetch_url(FOUND)[0]
    finally:
        session.close()

    # The search found the first address. The second one is only what the model wrote.
    assert opened == [FOUND]
    assert found == "returned_by_web_search"
    results = [
        event["payload"]["result"]
        for event in read_session_events(sessions / "provider-search.jsonl")
        if event.get("type") == "tool_result"
    ]
    assert results[1]["error_code"] == "web_fetch_provenance_required"
    assert FOUND in results[1]["fetchable_urls"]
    assert (
        "says nothing about whether something already found or told is right"
        in (results[1]["error"])
    )


def test_a_reply_without_a_search_adds_no_address() -> None:
    from alysis_code.llm.metadata import provider_search_results

    text = {"type": "output_text", "text": ANSWER}
    message = {"type": "message", "id": "msg_1", "role": "assistant", "content": [text]}
    assert provider_search_results(None) is None
    assert provider_search_results(_responses_provider_metadata({"output": [message]})) is None
