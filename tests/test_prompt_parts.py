"""The tools that joined a chat on the way, on every route that gets its history."""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from alysis_code.agent.prompt_reuse import join_late_tools
from alysis_code.agent.tool_discovery import SEARCH_RESULT_MAX_TOOLS
from alysis_code.config import AppConfig
from alysis_code.llm import openai_responses
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.factory import make_llm_client
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.metadata import (
    JOINED_TOOLS_KEY,
    attach_provider_metadata_to_assistant_message,
)
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.types import LLMError
from alysis_code.profile_presets import get_preset, make_profile_from_preset
from alysis_code.profiles import add_profile, set_active_profile


@pytest.fixture(autouse=True)
def _offline(tmp_path, monkeypatch):
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setattr(openai_responses, "_RESPONSES_REFUSED_JOINED_TOOLS", set())
    monkeypatch.setattr(
        httpx.HTTPTransport, "handle_request", lambda *_: pytest.fail("Expected MockTransport")
    )


def tool(name: str) -> dict[str, Any]:
    parameters = {"type": "object", "properties": {}, "additionalProperties": False}
    return {
        "type": "function",
        "function": {"name": name, "description": f"Εργαλείο {name}", "parameters": parameters},
    }


def history() -> list[dict[str, Any]]:
    """A turn with one search, and the next line."""
    call = {"id": "c1", "type": "function", "function": {"name": "search", "arguments": "{}"}}
    return [
        {"role": "system", "content": "Βοήθησε τον άνθρωπο."},
        {"role": "user", "content": "Find my notes"},
        {"role": "assistant", "content": "", "tool_calls": [call]},
        {
            "role": "tool",
            "tool_call_id": "c1",
            "content": "found: notes",
            JOINED_TOOLS_KEY: ["notes"],
        },
        {"role": "assistant", "content": "Τις βρήκα."},
        {"role": "user", "content": "Διάβασέ τες"},
    ]


def responses(handler: Any, **overrides: Any) -> OpenAIResponsesClient:
    values = {"base_url": "https://provider.invalid/v1", "api_key": "k", "model": "m"}
    values |= {"supports_prompt_parts": True, "transport": httpx.MockTransport(handler)}
    return OpenAIResponsesClient(**(values | overrides))


def keep(requests: list[dict[str, Any]], refuse: str = "") -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        requests.append(payload)
        if refuse and "additional_tools" in json.dumps(payload):
            return httpx.Response(400, json={"error": {"message": refuse}})
        body = {"id": f"resp_{len(requests)}", "status": "completed", "output_text": "ναι"}
        body["output"] = [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "ναι"}],
            }
        ]
        if payload.get("stream"):
            event = {"type": "response.completed", "response": body}
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"event: response.completed\ndata: {json.dumps(event)}\n\n",
            )
        return httpx.Response(200, json=body)

    return answer


@pytest.mark.parametrize("stream", [False, True])
def test_the_tool_joins_after_its_search_and_the_rest_stays_as_it_was(stream):
    requests: list[dict[str, Any]] = []
    client, tools = responses(keep(requests)), [tool("search"), tool("notes")]
    client.chat(messages=history(), tools=tools, stream=stream)
    plain = [{key: value for key, value in m.items() if key != JOINED_TOOLS_KEY} for m in history()]
    client.chat(messages=plain, tools=tools[:1], stream=stream)
    payload, before = requests
    assert payload["tools"] == before["tools"] and len(payload["tools"]) == 1
    at = next(n for n, i in enumerate(payload["input"]) if i.get("type") == "additional_tools")
    late = payload["input"].pop(at)
    assert payload["input"][at - 1]["output"] == "found: notes"
    assert late["role"] == "developer" and [entry["name"] for entry in late["tools"]] == ["notes"]
    assert payload["input"] == before["input"]


def test_the_results_of_one_step_stay_together():
    requests: list[dict[str, Any]] = []
    calls = [
        {"id": f"c{n}", "type": "function", "function": {"name": "search", "arguments": "{}"}}
        for n in range(3)
    ]
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "找到它们"},
        {"role": "assistant", "content": "", "tool_calls": calls},
        *({"role": "tool", "tool_call_id": f"c{n}", "content": f"{n}"} for n in range(3)),
    ]
    messages[2][JOINED_TOOLS_KEY] = ["notes"]
    messages[4][JOINED_TOOLS_KEY] = ["mail"]
    tools = [tool("search"), tool("notes"), tool("mail")]
    responses(keep(requests)).chat(messages=messages, tools=tools, stream=False)
    kinds = [item.get("type") or item.get("role") for item in requests[0]["input"]]
    assert kinds[-4:] == ["function_call_output"] * 3 + ["additional_tools"]
    assert [entry["name"] for entry in requests[0]["input"][-1]["tools"]] == ["notes", "mail"]


def test_a_forced_tool_stays_in_the_list_in_front():
    requests: list[dict[str, Any]] = []
    client = responses(keep(requests))
    tools = [tool("search"), tool("notes"), tool("send")]
    messages = history()
    messages[3][JOINED_TOOLS_KEY] = ["notes", "send"]
    forced = {"type": "function", "function": {"name": "send"}}
    client.chat(messages=messages, tools=tools, tool_choice=forced, stream=False)
    [payload] = requests
    assert [entry["name"] for entry in payload["tools"]] == ["search", "send"]
    [late] = [item for item in payload["input"] if item.get("type") == "additional_tools"]
    assert [entry["name"] for entry in late["tools"]] == ["notes"]
    assert payload["tool_choice"] == {"type": "function", "name": "send"}


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "words",
    ["Invalid value: 'additional_tools'.", "Unsupported input item.", "Invalid input."],
)
def test_only_a_refusal_of_joined_tools_puts_them_in_front(stream, words):
    requests: list[dict[str, Any]] = []
    client = responses(keep(requests, refuse=words))
    tools = [tool("search"), tool("notes")]
    if words == "Invalid input.":
        with pytest.raises(LLMError, match="Invalid input"):
            client.chat(messages=history(), tools=tools, stream=stream)
        assert client.joins_tools_in_conversation
        return
    assert client.chat(messages=history(), tools=tools, stream=stream).content == "ναι"
    assert client.chat(messages=history(), tools=tools, stream=stream).content == "ναι"
    refused, *plain = requests
    assert "additional_tools" in json.dumps(refused) and len(plain) == 2
    other = responses(keep(requests), supports_prompt_parts=False)
    other.chat(messages=history(), tools=tools, stream=stream)
    # The very request of a route without them.
    assert requests[-1]["input"] == plain[0]["input"] == plain[1]["input"]
    assert requests[-1]["tools"] == plain[0]["tools"] == plain[1]["tools"]


@pytest.mark.parametrize("joined", [False, True])
def test_a_stored_answer_is_continued_until_a_tool_joined(joined):
    # Only the message after the stored answer goes out. A joined tool has to be sent again where it
    # joined, so then the whole prompt goes out.
    requests: list[dict[str, Any]] = []
    client = responses(keep(requests), base_url="https://api.openai.com/v1")
    tools = [tool("search"), tool("notes")]
    first: dict[str, Any] = {"role": "user", "content": "Bonjour"}
    if joined:
        first[JOINED_TOOLS_KEY] = ["notes"]
    answer = client.chat(messages=[first], tools=tools, stream=False)
    reply = attach_provider_metadata_to_assistant_message(
        {"role": "assistant", "content": answer.content}, answer
    )
    second = {"role": "user", "content": "Συνέχισε"}
    client.chat(messages=[first, reply, second], tools=tools, stream=False)
    payload = requests[1]
    assert ("previous_response_id" in payload) is not joined
    assert "Συνέχισε" in json.dumps(payload["input"][-1], ensure_ascii=False)
    assert (len(payload["input"]) == 1) is not joined


@pytest.mark.parametrize("route", ["responses", "compat", "anthropic", "gemini"])
def test_no_provider_is_sent_the_note_itself(route):
    # A chat moves between models: the history stays, with what was noted for another provider.
    sent: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.decode())
        return httpx.Response(400, json={"error": {"message": "stop here"}})

    kind = {
        "responses": OpenAIResponsesClient,
        "compat": OpenAICompatClient,
        "anthropic": AnthropicMessagesClient,
        "gemini": GeminiGenerateContentClient,
    }[route]
    client = kind(
        base_url="https://provider.invalid/v1",
        api_key="k",
        model="m",
        transport=httpx.MockTransport(answer),
    )
    with pytest.raises(LLMError):
        client.chat(messages=history(), tools=[tool("search"), tool("notes")], stream=False)
    assert sent
    for body in sent:
        assert "notes" in body and "_alysis" not in body
        assert "additional_tools" not in body


@pytest.mark.usefixtures("authorized_hosted_models")
@pytest.mark.parametrize(
    ("preset", "model", "supported"),
    [
        ("alysis", "gpt-6-luna", True),
        ("openai-responses", "gpt-6-luna", True),
        ("openai-responses", "gpt-6.1-terra", True),
        ("openai-responses", "gpt-5.6-sol", True),
        ("openai-responses", "gpt-5.5", False),
    ],
)
def test_the_route_declares_whether_it_takes_them(preset, model, supported):
    profile = replace(make_profile_from_preset(get_preset(preset)), default_model=model)
    cfg = AppConfig(model=model, base_url=profile.base_url)
    add_profile(cfg, profile)
    set_active_profile(cfg, profile.name)
    client = make_llm_client(cfg=cfg, api_key="slk_test", model=model)
    assert client.joins_tools_in_conversation is supported


def session(client: Any, *contents: str) -> Any:
    messages = [{"role": "user", "content": content} for content in contents]
    return SimpleNamespace(client=client, messages=messages, front_tools=None)


def notes(chat: Any) -> list[list[str]]:
    return [message.get(JOINED_TOOLS_KEY, []) for message in chat.messages]


def test_a_tool_joins_once_and_loses_its_place_when_it_is_gone():
    chat = session(responses(keep([])), "ένα")
    join_late_tools(chat, ["search", "send"])
    assert notes(chat) == [[]]
    chat.messages.append({"role": "user", "content": "δύο"})
    for _again in range(2):
        join_late_tools(chat, ["search", "send", "notes"])
    assert notes(chat) == [[], ["notes"]]
    chat.messages.append({"role": "user", "content": "τρία"})
    join_late_tools(chat, ["search", "send"])
    assert notes(chat) == [[], [], []]
    join_late_tools(chat, ["search", "send", "notes"])
    assert notes(chat) == [[], [], ["notes"]]


@pytest.mark.parametrize("change", ["another model", "another set of tools"])
def test_a_new_start_puts_every_tool_in_front(change):
    chat = session(responses(keep([])), "un", "deux")
    join_late_tools(chat, ["search"])
    offered = ["search", "notes"]
    join_late_tools(chat, offered)
    assert notes(chat) == [[], ["notes"]]
    if change == "another model":
        chat.client = responses(keep([]), model="other")
    else:
        offered += [f"tool_{n}" for n in range(SEARCH_RESULT_MAX_TOOLS + 1)]
    join_late_tools(chat, offered)
    assert notes(chat) == [[], []]
    assert chat.front_tools[1] == frozenset(offered)


def test_a_route_that_cant_use_them_gets_no_notes():
    chat = session(responses(keep([]), supports_prompt_parts=False), "hola")
    join_late_tools(chat, ["search"])
    assert chat.messages == [{"role": "user", "content": "hola"}] and chat.front_tools is None
