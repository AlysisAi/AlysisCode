"""Exercise the actual provider transports with the two app-card tools and pinned plugin catalog.

Only network responses and the local consent gesture are simulated. No live credentials are used.
"""

from __future__ import annotations

import json
import re
import tomllib
from types import SimpleNamespace

import httpx
import pytest

from alysis_code.acp.owl_connections import OwlConnections, desktop_directory
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent.tool_discovery import install_tool_discovery, model_visible
from alysis_code.extensions.bundled import bundled_manifest
from alysis_code.extensions.registry import load_registry
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.base import effective_tools_for_client
from alysis_code.llm.gemini_generate_content import GeminiGenerateContentClient
from alysis_code.llm.gemini_interactions import GeminiInteractionsClient
from alysis_code.llm.metadata import assistant_message_from_response
from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.protocols import PROVIDER_PROTOCOL_CAPABILITIES
from alysis_code.llm.provider_limits import ProviderRetrySettings
from alysis_code.mcp.connector_host import VERIFIED_CONNECTOR_PLUGIN_IDS, connector_tool_name
from alysis_code.tools.registry import require_builtin_tool_metadata

ROUTES = [
    pytest.param(cap.provider_key, cap.protocol, id=f"{cap.provider_key}-{cap.protocol}")
    for cap in PROVIDER_PROTOCOL_CAPABILITIES
    if cap.supports_tool_calling
]
CLIENTS = {
    "openai_compat": (OpenAICompatClient, "compatible-chat"),
    "openai_responses": (OpenAIResponsesClient, "gpt-5.5"),
    "anthropic_messages": (AnthropicMessagesClient, "claude-sonnet-4-6"),
    "gemini_generate_content": (GeminiGenerateContentClient, "gemini-3.1-pro"),
}


@pytest.fixture(scope="module")
def plugins():
    entries = [e for e in load_registry().extensions if e.id in VERIFIED_CONNECTOR_PLUGIN_IDS]
    assert set(e.id for e in entries) == set(VERIFIED_CONNECTOR_PLUGIN_IDS)
    return entries


def _work_tool(name):
    meta = require_builtin_tool_metadata(name)
    return ToolDef(name, meta.description, meta.parameters, lambda _: {}, {"tool_type": "builtin"})


def _tools(owls):
    cards = OwlConnections()
    tools = (
        [cards.search_tool(), cards.tool()]
        if owls
        else [_work_tool("find_apps"), _work_tool("offer_plugin_connection")]
    )
    return {t.name: t for t in tools}


def _wire_schemas(body):
    result = {}
    for item in body["tools"]:
        for tool in item.get("functionDeclarations", [item.get("function", item)]):
            if "name" in tool:
                result[tool["name"]] = tool.get("parameters", tool.get("input_schema"))
    return result


def _reply(protocol, name, args, index):
    call = {"name": name, "arguments": json.dumps(args)}
    identifier = f"call_{index}"
    if protocol == "openai_compat":
        return {
            "id": f"chatcmpl-{index}",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "tool_calls",
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{"type": "function", "id": identifier, "function": call}],
                    },
                }
            ],
        }
    if protocol == "openai_responses":
        return {
            "id": f"resp_{index}",
            "output": [
                {
                    "type": "function_call",
                    "id": f"fc_{index}",
                    "call_id": identifier,
                    "status": "completed",
                    **call,
                }
            ],
        }
    if protocol == "anthropic_messages":
        return {
            "id": f"msg_{index}",
            "stop_reason": "tool_use",
            "content": [{"type": "tool_use", "id": identifier, "name": name, "input": args}],
        }
    assert protocol == "gemini_generate_content"
    return {
        "responseId": f"resp_{index}",
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [
                        {
                            "functionCall": {"id": identifier, "name": name, "args": args},
                            "thoughtSignature": "fixture",
                        }
                    ],
                }
            }
        ],
    }


@pytest.mark.parametrize("provider,protocol", ROUTES)
@pytest.mark.parametrize("owls", [False, True], ids=["work", "owls"])
def test_connection_round_trip_for_each_tool_route(provider, protocol, owls, plugins):
    """The host owns the identity. Switching the model must preserve it and the reason."""
    # The Work desktop owns GitHub, each Google service and custom servers.
    # A provider must preserve these IDs even on builds that hide the service.
    if not owls:
        plugins = [e for e in load_registry().extensions if e.source_kind == "bundled"]
        plugins.extend(
            [
                SimpleNamespace(id="custom.notes", name="Project Notes"),
                SimpleNamespace(id="hub.planner", name="Team Planner"),
            ]
        )
    kind, model = CLIENTS[protocol]
    tools = _tools(owls)
    offer = "connect_owl_app" if owls else "offer_plugin_connection"
    reason = "Revisar las tareas pendientes de esta semana."
    install_tool_discovery(tools, defer_builtin_schemas=True, compact_owl_catalog=owls)
    schemas = [t.as_openai_tool() for t in tools.values() if model_visible(t)]
    requests = []

    def handler(request):
        body = json.loads(request.content)
        hosted_gemini = provider == "alysis" and protocol == "gemini_generate_content"
        if hosted_gemini:
            body = body["request"]
        wire = _wire_schemas(body)
        for key in ("find_apps", offer):
            assert wire[key]["type"].lower() == "object"
            assert set(wire[key]["properties"]) == set(tools[key].parameters["properties"])
            assert set(wire[key]["required"]) == set(tools[key].parameters["required"])
        index = len(requests)
        requests.append(body)
        entry = plugins[index // 2]
        if index % 2:
            assert entry.id in json.dumps(body)
            args = (
                {
                    "app": entry.id,
                    "benefit": reason,
                    "check_only": False,
                    "introduction": (None, "", "x" * 181)[index % 3],
                    "next_step": "Después resumiré las fechas.",
                }
                if owls
                else {"plugin": entry.id, "reason": reason}
            )
            reply = _reply(protocol, offer, args, index)
        else:
            reply = _reply(protocol, "find_apps", {"query": entry.name}, index)
        if hosted_gemini:
            reply["candidates"][0]["finishReason"] = "STOP"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(reply)}\n\n",
            )
        return httpx.Response(200, json=reply)

    client = kind(
        base_url="https://provider.test/v1",
        model=model,
        api_key="fixture",
        provider_key=provider,
        transport=httpx.MockTransport(handler),
        provider_retry_settings=ProviderRetrySettings(max_retries=0),
    )
    for entry in plugins:
        messages = [{"role": "user", "content": f"Revisa mis tareas en {entry.name}."}]
        first = client.chat(messages=messages, tools=schemas, max_tokens=4096)
        [search] = first.tool_calls
        assert search.name == "find_apps" and search.arguments == {"query": entry.name}
        messages.extend(
            [
                assistant_message_from_response(first),
                {
                    "role": "tool",
                    "tool_call_id": search.id,
                    "name": search.name,
                    "content": json.dumps(
                        {"apps": [{"name": entry.name, "id": entry.id}], "partial": False}
                    ),
                },
            ]
        )
        [call] = client.chat(messages=messages, tools=schemas, max_tokens=4096).tool_calls
        assert call.name == offer
        assert call.arguments["benefit" if owls else "reason"] == reason
        assert call.arguments["app" if owls else "plugin"] == entry.id
        if owls:
            cards = OwlConnections()
            cards.desktop = desktop_directory(
                [{"id": entry.id, "name": entry.name, "aliases": []}], frozenset()
            )
            assert entry.id in cards.desktop
            seen = []

            def choose(event, *, seen=seen, cards=cards, entry=entry):
                if event["stage"] != "card":
                    return
                seen.append(event)
                cmd = {"requestId": event["requestId"]}
                assert cards.command({**cmd, "type": "connect.start"}) == {
                    "accepted": True,
                    "pluginId": entry.id,
                }
                cards.command({**cmd, "type": "connect.dismiss"})

            cards.begin(choose)
            assert cards.check(call.arguments)["status"] == "dismissed"
            [card] = seen
            assert card["app"] == {"name": entry.name, "icon": entry.id}
            assert "introduction" not in card
            assert card["next_step"] == "Después resumiré las fechas."
    assert len(requests) == 2 * len(plugins)


def test_text_only_client_never_receives_connection_tools():
    client = GeminiInteractionsClient(
        base_url="https://provider.test", model="gemini-3.1-pro", api_key="fixture"
    )
    assert (
        effective_tools_for_client(
            client, [tool.as_openai_tool() for tool in _tools(True).values()]
        )
        is None
    )


@pytest.mark.parametrize("owls", [False, True])
def test_connector_discovery_with_every_reviewed_action_and_a_small_tool_budget(plugins, owls):
    tools = _tools(owls)
    names = {}
    for entry in plugins:
        manifest = tomllib.loads(bundled_manifest(entry).decode())
        [connector] = manifest["components"]["verified_connector"]
        for action in connector["tools"]:
            name = connector_tool_name(entry.id, action["name"])
            assert re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) and name not in tools
            tools[name] = ToolDef(
                name,
                entry.name,
                {"type": "object", "properties": {}},
                lambda _: {},
                {"tool_type": "mcp", "plugin_id": entry.id},
            )
            names.setdefault(entry.id, name)
    install_tool_discovery(
        tools, declared_tool_limit=32, defer_builtin_schemas=True, compact_owl_catalog=owls
    )
    for plugin, name in names.items():
        tools["tool_search"].run({"names": [name]})
        assert model_visible(tools[name]), plugin
        assert all(model_visible(tools[key]) for key in _tools(owls))
        assert sum(model_visible(t) for t in tools.values()) <= 32
