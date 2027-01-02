import copy
import io
from dataclasses import replace

import pytest
from test_batching_guidance_delivery import (
    _isolated_offline_environment as _isolated_offline_environment,
)
from test_ide_stdio_bridge import _send_bridge_request, _wait_for_job_workers
from test_read_ledger_delivery_boundary import _Client, _response, _session

from alysis_code.agent import session as session_module
from alysis_code.agent.llm_calls import _registered_tool_schema_list
from alysis_code.agent.prompt_context import request_model_identity
from alysis_code.agent.tool_discovery import install_tool_discovery, offer_turn_tools
from alysis_code.agent.tools_assembly import ToolDef
from alysis_code.cli_impl.commands import welcome
from alysis_code.config import AppConfig
from alysis_code.context.tool_schema_budgeter import (
    DEFAULT_TOOL_SCHEMA_BUDGET_TOKENS,
    tool_schema_token_total,
)
from alysis_code.ide import stdio_bridge
from alysis_code.llm.types import LLMResponse, ToolCall


def tool(name, description="Inventory lookup", **metadata):
    return ToolDef(
        name=name,
        description=description,
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        run=lambda _: {"observed": name},
        metadata={"tool_type": "mcp", **metadata},
    )


def owl_memory_tools():
    name = "mcp__agents__memory_update"
    return {
        name: tool(
            name,
            "Save one fact for this owl.",
            schema_up_front=True,
            mcp_server_id="agents",
            host_mcp_tool="memory_update",
        ),
        "mcp__files__write": tool("mcp__files__write", "Save a note file."),
    }


@pytest.mark.parametrize(
    "lookup",
    [
        {"query": "save memory"},
        {"names": ["memory_update"]},
        {"names": ["mcp__agents__memory_update"]},
    ],
)
def test_owl_can_find_the_memory_action_by_its_host_name(lookup):
    name = "mcp__agents__memory_update"
    tools = owl_memory_tools()
    install_tool_discovery(tools, compact_owl_catalog=True)
    result = tools["tool_search"].run(lookup)
    assert [entry["name"] for entry in result["already_available"]] == [name]
    assert "memory_update" not in tools


def test_owl_memory_lookup_loads_only_the_existing_action_and_stays_with_its_owl():
    name = "mcp__agents__memory_update"
    first = owl_memory_tools()
    original = first[name].run
    install_tool_discovery(first, compact_owl_catalog=True, up_front_schema_chars=0)
    result = first["tool_search"].run({"names": ["memory_update", name]})
    assert [entry["name"] for entry in result["tools"]] == [name]
    assert first[name].run is original
    second = owl_memory_tools()
    del second[name]
    install_tool_discovery(second, compact_owl_catalog=True, previous_tools=first)
    for action in ["memory_update", name]:
        with pytest.raises(ValueError, match="unavailable"):
            second["tool_search"].run({"names": [action]})


@pytest.mark.parametrize("case", ["collision", "configured", "different_host", "outside_owls"])
def test_memory_lookup_requires_a_unique_host_action_for_this_owl(case):
    name = "mcp__agents__memory_update"
    tools = owl_memory_tools()
    if case == "collision":
        tools["mcp__notes__memory_update"] = tool("mcp__notes__memory_update")
    elif case == "configured":
        del tools[name].metadata["host_mcp_tool"]
    elif case == "different_host":
        tools[name].metadata["mcp_server_id"] = "agents-2"
    install_tool_discovery(tools, compact_owl_catalog=case != "outside_owls")
    with pytest.raises(ValueError, match="unavailable"):
        tools["tool_search"].run({"names": ["memory_update"]})


def overview_tools():
    tools = {}
    for action in ("list_bots", "trigger_info", "list_unread_notifications"):
        name = f"mcp__agents__{action}"
        tools[name] = tool(
            name,
            schema_up_front=action != "list_unread_notifications",
            mcp_server_id="agents",
            host_mcp_tool=action,
            owl_observed_read=True,
        )
    return tools


def test_owl_overview_finds_both_offered_and_deferred_reads():
    tools = overview_tools()
    original = tools.copy()
    alert = "mcp__agents__list_unread_notifications"
    install_tool_discovery(tools, compact_owl_catalog=True)
    found = tools["tool_search"].run(
        {"names": ["list_bots", "trigger_info", "list_unread_notifications", alert]}
    )
    assert [entry["name"] for entry in found["tools"]] == [alert]
    assert [entry["name"] for entry in found["already_available"]] == [
        "mcp__agents__list_bots",
        "mcp__agents__trigger_info",
    ]
    assert tools[alert].metadata["schema_loaded"]
    assert all(tools[name] is action for name, action in original.items())
    assert set(tools) == {*original, "tool_search"}


def test_a_search_says_which_tools_it_already_has_do_what_the_words_ask():
    # An owl searched for a way to run a command, heard only of other tools, and told its person
    # that it couldn't open its files. The tool it had says so in its description, not its name.
    texts = {
        "mcp__agents__vm_exec": "Run a shell command. Your files are there: list and read them.",
        "mcp__agents__make_file": "Make a file for the person.",
        "mcp__mail__list_messages": "List the messages in a folder.",
        "mcp__mail__send_message": "Send a message to a person.",
        "mcp__mail__move_message": "Move a message to a folder.",
        "mcp__calendar__create_event": "Put an event in a calendar.",
        "mcp__calendar__delete_event": "Take an event out of a calendar.",
        "mcp__notes__find": "Βρίσκει μια σημείωση.",
    }
    tools = {
        name: replace(tool(name, schema_up_front=True), description=text)
        for name, text in texts.items()
    }
    tools["mcp__agents__show_widget"] = tool("mcp__agents__show_widget")
    install_tool_discovery(tools, compact_owl_catalog=True)

    def told(query, **more):
        found = tools["tool_search"].run({"query": query, **more})
        return [entry["name"].rsplit("__", 1)[-1] for entry in found.get("already_available", [])]

    assert told("command shell") == ["vm_exec"]
    # Others whose names have a word of the search don't hide it, however many they are.
    assert told("list files") == ["list_messages", "make_file", "vm_exec"]
    assert "vm_exec" in told("list files", limit=1)
    assert told("read csv file")[-1] == "vm_exec"
    assert told("σημείωση") == ["find"]
    # Words that no tool has don't hide the one that another word names.
    assert told("δες το calendar μου για αύριο") == ["create_event", "delete_event"]
    assert told("dentist appointment calendar Thursday") == ["create_event", "delete_event"]
    assert told("ssh shell kubectl") == ["vm_exec"]
    # A word most of them have says nothing of a tool.
    assert told("book a flight") == []
    assert told("ημερολόγιο") == told("") == []


def test_an_owl_that_searches_for_its_files_in_any_words_hears_of_its_command_tool():
    command = "mcp__agents__vm_exec"
    tools = {
        command: tool(
            command,
            "Run a shell command.",
            schema_up_front=True,
            mcp_server_id="agents",
            host_mcp_tool="vm_exec",
        ),
        "mcp__mail__move_message": tool("mcp__mail__move_message", "Move a message to a folder."),
    }
    without = {name: one for name, one in tools.items() if name != command}
    install_tool_discovery(tools, compact_owl_catalog=True)
    install_tool_discovery(without, compact_owl_catalog=True)
    for query in ("finance folder", "φάκελος οικονομικών", "Dateien lesen", "打开文件"):
        assert command in tools["tool_search"].run({"query": query})["guidance"]
        assert "your own computer" not in without["tool_search"].run({"query": query})["guidance"]
    # One it lists isn't named twice.
    found = tools["tool_search"].run({"query": "shell"})
    assert found["already_available"][0]["name"] == command
    assert command not in found["guidance"]


def test_a_word_most_tools_have_hardly_counts_in_an_owls_search():
    texts = {f"mcp__app__{name}": "Work with the items in the app." for name in "abcdefgh"}
    texts["mcp__app__items_in_the_app"] = "Something else."
    texts["mcp__app__z"] = "Archive it."
    tools = {name: replace(tool(name), description=text) for name, text in texts.items()}
    install_tool_discovery(tools, compact_owl_catalog=True)
    found = tools["tool_search"].run({"query": "archive items in the app"})
    assert found["tools"][0]["name"] == "mcp__app__z"
    # Where every tool has it, it still finds them.
    assert tools["tool_search"].run({"query": "app"})["matched_count"] == len(texts)


@pytest.mark.parametrize(
    "case", ["missing", "collision", "configured", "renamed", "untrusted", "off"]
)
def test_overview_short_name_cannot_borrow_a_registration_or_cross_sessions(case):
    previous = overview_tools()
    install_tool_discovery(previous, compact_owl_catalog=True)
    name = "mcp__agents__list_unread_notifications"
    previous["tool_search"].run({"names": [name]})
    tools = overview_tools()
    if case == "missing":
        del tools[name]
    elif case == "collision":
        other = "mcp__other__list_unread_notifications"
        tools[other] = tool(other)
    elif case == "configured":
        del tools[name].metadata["host_mcp_tool"]
    elif case == "renamed":
        tools[name].metadata["mcp_server_id"] = "agents-2"
    elif case == "untrusted":
        tools[name].metadata["owl_observed_read"] = False
    install_tool_discovery(
        tools, compact_owl_catalog=case != "off", up_front_schema_chars=0, previous_tools=previous
    )
    with pytest.raises(ValueError, match="unavailable"):
        tools["tool_search"].run({"names": ["list_unread_notifications"]})


@pytest.mark.parametrize("action", ["mark_notifications_read", "trigger", "list_threads"])
def test_overview_discovery_does_not_expand_other_short_names(action):
    name = f"mcp__agents__{action}"
    tools = {name: tool(name, mcp_server_id="agents", host_mcp_tool=action, owl_observed_read=True)}
    install_tool_discovery(tools, compact_owl_catalog=True)
    with pytest.raises(ValueError, match="unavailable"):
        tools["tool_search"].run({"names": [action]})


def test_session_installs_bounded_discovery_for_client_capacity_preference(tmp_path, monkeypatch):
    client = _Client([])
    client.prefers_deferred_tool_schemas = True
    session = _session(tmp_path, monkeypatch, client)
    try:
        from alysis_code.agent.tool_discovery import model_visible

        assert "tool_search" in session.tools
        assert model_visible(session.tools["fs_read"])
        assert model_visible(session.tools["shell_run"])
        optional = session.tools["shell_background"]
        handler = optional.run
        assert not model_visible(optional)
        loaded = session.tools["tool_search"].run({"names": ["shell_background"]})
        assert loaded["tools"][0]["name"] == "shell_background"
        assert model_visible(optional)
        assert optional.run is handler
    finally:
        session.close()


def test_model_refresh_keeps_the_exclusive_host_tool_surface(tmp_path, monkeypatch):
    client = _Client([])
    client.prefers_deferred_tool_schemas = True
    host_tool = tool("host_inventory")
    session = _session(tmp_path, monkeypatch, client, tools_override={host_tool.name: host_tool})
    try:
        assert session.tools == {host_tool.name: host_tool}
        original_tool_list = session.tool_list
        welcome._rebuild_session_tools_for_mode(session=session, mode=session.mode)
        assert session.tools == {host_tool.name: host_tool}
        assert session.tool_list is original_tool_list
    finally:
        session.close()


def names(tools):
    return [schema["function"]["name"] for schema in _registered_tool_schema_list(tools, [])]


def test_large_ide_catalog_discovers_optional_tools_through_normal_dispatch(tmp_path, monkeypatch):
    original_build_tools = session_module.build_tools
    original_schema_tokens = []

    def build_large_catalog(**kwargs):
        tools = original_build_tools(**kwargs)
        for index in range(30):
            name = f"optional_inventory_operation_{index}"
            tools[name] = tool(
                name, "Inventory lookup and reporting operation. " * 33, tool_type="builtin"
            )
        original_schema_tokens.append(
            tool_schema_token_total([tool_def.as_openai_tool() for tool_def in tools.values()])
        )
        return tools

    guard_calls = []

    class Guard:
        def __init__(self, guard):
            self.guard = guard

        def check_tool_call(self, tool_name, arguments, *, resolve_rel_path=None):
            guard_calls.append((tool_name, arguments.get("max_items")))
            self.guard.check_tool_call(tool_name, arguments, resolve_rel_path=resolve_rel_path)

    class RecordingClient(_Client):
        def __init__(self):
            super().__init__(
                [
                    _response(
                        ToolCall(id="find", name="tool_search", arguments={"names": ["repo_map"]})
                    ),
                    _response(ToolCall(id="map", name="repo_map", arguments={"max_items": 1})),
                    LLMResponse(content="Ελέγχθηκε η δομή του έργου.", tool_calls=[], raw={}),
                ]
            )
            self.schemas = []
            self.messages = []

        def chat(self, **kwargs):
            self.schemas.append(copy.deepcopy(kwargs["tools"]))
            self.messages.append(copy.deepcopy(kwargs["messages"]))
            return super().chat(**kwargs)

    monkeypatch.setattr(session_module, "build_tools", build_large_catalog)
    monkeypatch.setattr(welcome, "build_tools", build_large_catalog)
    client = RecordingClient()
    initial_identity = request_model_identity(client)
    replacement_model = "other-work-model"
    monkeypatch.setattr(session_module, "_make_session_llm_client", lambda **_kwargs: client)
    config = AppConfig(model=client.model, routing_mode="code_only", skills_enabled=False)
    # Windows small enough that the catalog is large for them: on a quarter of a large window
    # the built-ins all go with every request.
    config.extra_fields = {
        "model_metadata_overrides": {
            "models": {
                model: {
                    "context_window_tokens": 32_000,
                    "max_output_tokens": 4096,
                }
                for model in (client.model, replacement_model)
            }
        }
    }
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: config)

    def create_agent(**kwargs):
        kwargs["tool_dispatch_guard"] = Guard(kwargs["tool_dispatch_guard"])
        kwargs["api_key_override"] = "unused-local-key"
        return session_module.create_session(**kwargs, enable_compaction=False)

    out = io.StringIO()
    bridge = stdio_bridge.StdioBridge(stdout=out, create_session_fn=create_agent)
    try:
        created = _send_bridge_request(
            bridge,
            out,
            "session.create",
            {
                "workspace": str(tmp_path),
                "mode": "readonly",
                "max_steps": 5,
            },
        )
        assert created["ok"] is True, created
        session_id = created["result"]["session_id"]
        sent = _send_bridge_request(
            bridge,
            out,
            "chat.send",
            {
                "session_id": session_id,
                "message": "Έλεγξε τη δομή του έργου.",
            },
        )
        assert sent["ok"] is True, sent
        _wait_for_job_workers(bridge)
        initial_names, discovered_names, *_ = [
            {schema["function"]["name"] for schema in schemas} for schemas in client.schemas
        ]
        assert {
            "tool_search",
            "fs_read",
            "capability_status",
        } <= initial_names
        assert "repo_map" not in initial_names and "repo_map" in discovered_names
        assert ("repo_map", 1) in guard_calls
        assert tool_schema_token_total(client.schemas[0]) < DEFAULT_TOOL_SCHEMA_BUDGET_TOKENS
        assert original_schema_tokens[0] > DEFAULT_TOOL_SCHEMA_BUDGET_TOKENS
        assert {"shell_run", "artifact_check"}.isdisjoint(initial_names | discovered_names)
        assert all(
            messages[0] == {"role": "system", "content": initial_identity}
            for messages in client.messages
        )

        switched = _send_bridge_request(
            bridge, out, "session.setMode", {"session_id": session_id, "mode": "review"}
        )
        assert switched["ok"] is True, switched
        agent = bridge._sessions[session_id].agent_session
        review_names = {schema["function"]["name"] for schema in agent.tool_list}
        assert {"tool_search", "shell_run", "document_operation"} <= review_names
        assert "repo_map" not in review_names
        assert tool_schema_token_total(agent.tool_list) < DEFAULT_TOOL_SCHEMA_BUDGET_TOKENS

        refreshed = _send_bridge_request(
            bridge, out, "session.setModel", {"session_id": session_id, "model": replacement_model}
        )
        assert refreshed["ok"] is True, refreshed
        client.responses.extend(
            [
                _response(
                    ToolCall(id="find-new", name="tool_search", arguments={"names": ["repo_map"]})
                ),
                _response(ToolCall(id="map-new", name="repo_map", arguments={"max_items": 2})),
                LLMResponse(content="Η δομή επανελέγχθηκε.", tool_calls=[], raw={}),
            ]
        )
        second_turn_start = len(client.schemas)
        sent = _send_bridge_request(
            bridge, out, "chat.send", {"session_id": session_id, "message": "Έλεγξε ξανά."}
        )
        assert sent["ok"] is True, sent
        _wait_for_job_workers(bridge)
        assert (
            tool_schema_token_total(client.schemas[second_turn_start])
            < DEFAULT_TOOL_SCHEMA_BUDGET_TOKENS
        )
        assert ("repo_map", 2) in guard_calls
        assert client.model == replacement_model
        assert client.messages[second_turn_start][0] == {
            "role": "system",
            "content": request_model_identity(client),
        }
        assert all(message.get("content") != initial_identity for message in agent.messages)
        assert all(
            message.get("content") != request_model_identity(client) for message in agent.messages
        )
    finally:
        bridge.close()


def test_eager_schema_budget_does_not_count_already_deferred_connectors():
    tools = {
        "browse": tool("browse", tool_type="builtin"),
        "inventory": tool("inventory", "Inventory reference. " * 200),
    }
    original_eager_size = tool_schema_token_total([tools["browse"].as_openai_tool()])
    install_tool_discovery(tools, eager_schema_budget_tokens=original_eager_size)
    assert set(names(tools)) == {"browse", "tool_search"}


def test_discovery_loads_only_results_and_preserves_registration():
    tools = {str(i): tool(str(i)) for i in range(12)}
    install_tool_discovery(tools)
    assert names(tools) == ["tool_search"]
    result = tools["tool_search"].run({"query": "Inventory", "limit": 2})
    assert result["matched_count"] == 12
    assert result["next_offset"] == 2
    assert set(names(tools)) == {"tool_search", "0", "1"}
    assert len(tools) == 13
    assert tools["0"].run({}) == {"observed": "0"}
    with pytest.raises(ValueError, match="unavailable"):
        tools["tool_search"].run({"names": ["not_authorized"]})


def test_a_name_that_does_not_exist_is_answered_with_the_tools_that_come_close():
    tools = {name: tool(name) for name in ("ledger_output", "ledger_wait", "weather_today")}
    tools["ledger_run"] = tool("ledger_run", tool_type="builtin")
    install_tool_discovery(tools)
    with pytest.raises(ValueError) as refused:
        tools["tool_search"].run({"names": ["ledger_poll"]})
    said = str(refused.value)
    assert "unavailable" in said and "ledger_poll" in said
    assert all(name in said for name in ("ledger_output", "ledger_wait", "ledger_run"))
    assert "weather_today" not in said
    # Nothing was loaded by a request that failed.
    assert "ledger_output" not in names(tools)
    with pytest.raises(ValueError) as refused:
        tools["tool_search"].run({"names": ["άγνωστο"]})
    assert str(refused.value).endswith("άγνωστο")


def test_asking_for_a_tool_already_offered_says_so_instead_of_calling_it_unknown():
    # A host's server partly up front: the model asks for its tools by name, one of which it
    # already has. Told that one was unknown, a model concluded the action couldn't be done.
    tools = {
        "mcp__crm__create_note": tool("mcp__crm__create_note", "Δημιουργεί σημείωση"),
        "mcp__crm__delete_note": tool("mcp__crm__delete_note", "Deletes a note"),
        "mcp__crm__list_notes": tool("mcp__crm__list_notes", "Lists notes"),
    }
    tools["mcp__crm__create_note"].metadata["schema_up_front"] = True
    install_tool_discovery(tools, declared_tool_limit=128)
    assert set(names(tools)) == {"tool_search", "mcp__crm__create_note"}
    result = tools["tool_search"].run({"names": ["mcp__crm__create_note", "mcp__crm__delete_note"]})
    assert [entry["name"] for entry in result["tools"]] == ["mcp__crm__delete_note"]
    assert [entry["name"] for entry in result["already_available"]] == ["mcp__crm__create_note"]
    assert "already_available" in result["guidance"]
    assert set(names(tools)) == {"tool_search", "mcp__crm__create_note", "mcp__crm__delete_note"}
    # Asking only for a tool already offered keeps what an earlier search loaded.
    again = tools["tool_search"].run({"names": ["mcp__crm__create_note"]})
    assert again["tools"] == []
    assert [entry["name"] for entry in again["already_available"]] == ["mcp__crm__create_note"]
    assert "mcp__crm__delete_note" in names(tools)
    # A name no server offers is still refused.
    with pytest.raises(ValueError, match="unavailable"):
        tools["tool_search"].run({"names": ["mcp__crm__send_to_everyone"]})


def _turn_message_tool(name="send_chat_message"):
    # A tool a turn adds for itself (as an owl's chat messages are), not in the session's catalog.
    return ToolDef(
        name=name,
        description="Send one chat message to the person.",
        parameters={"type": "object", "properties": {"text": {"type": "string"}}},
        run=lambda _: {"received": True},
        metadata={"eager_schema": True},
    )


@pytest.mark.parametrize(
    "lookup",
    [
        {"names": ["send_chat_message"]},
        {"query": "send_chat_message"},
        {"query": "send chat message"},
        {"query": "envoyer send_chat_message"},
    ],
)
def test_a_search_for_a_tool_this_turn_added_says_it_is_already_there(lookup):
    # The model looked for the tool its guidance named, which the turn had added. Told only of
    # other tools, it kept searching for it instead of answering.
    tools = {
        "mcp__crm__create_note": tool("mcp__crm__create_note", "Creates a note"),
        "mcp__mail__send_message": tool("mcp__mail__send_message", "Sends an email"),
    }
    install_tool_discovery(tools, declared_tool_limit=128)
    search = tools["tool_search"]
    with pytest.raises(ValueError, match="unavailable"):
        search.run({"names": ["send_chat_message"]})
    turn = {**tools, "send_chat_message": _turn_message_tool()}
    offer_turn_tools(search, turn)
    result = search.run(lookup)
    assert [entry["name"] for entry in result["already_available"]][:1] == ["send_chat_message"]
    assert "call them directly" in result["guidance"]
    # The session's own catalog is unchanged.
    assert "send_chat_message" not in tools


@pytest.mark.parametrize("query", ["create_note", "create_note για την αγορά", "读 create_note"])
def test_a_search_for_a_tool_it_has_brings_no_others(query):
    # Shown six other tools and told those were loaded, a model searched for the same tool again.
    tools = {
        "create_note": tool(
            "create_note", "Creates a note", tool_type="builtin", eager_schema=True
        ),
        "mcp__crm__create_notebook": tool("mcp__crm__create_notebook", "Creates a notebook"),
    }
    install_tool_discovery(tools, declared_tool_limit=128)
    result = tools["tool_search"].run({"query": query})
    assert result["tools"] == []
    assert [entry["name"] for entry in result["already_available"]] == ["create_note"]
    assert result["guidance"].startswith("You already have")


def test_a_tool_the_turn_left_out_is_unavailable_to_a_search():
    tools = {
        "mcp__crm__create_note": tool("mcp__crm__create_note", "Creates a note"),
        "connect_app": ToolDef(
            name="connect_app",
            description="Connect an app.",
            parameters={"type": "object", "properties": {}},
            run=lambda _: {},
        ),
    }
    install_tool_discovery(tools, declared_tool_limit=128)
    search = tools["tool_search"]
    assert [e["name"] for e in search.run({"names": ["connect_app"]})["already_available"]] == [
        "connect_app"
    ]
    turn = {name: entry for name, entry in tools.items() if name != "connect_app"}
    offer_turn_tools(search, turn)
    with pytest.raises(ValueError, match="unavailable"):
        search.run({"names": ["connect_app"]})
    assert "already_available" not in search.run({"query": "connect app"})


@pytest.mark.parametrize(
    ("tool_type", "policy"),
    [("builtin", {"defer_builtin_schemas": True}), ("mcp", {"declared_tool_limit": 128})],
)
def test_a_search_for_another_tool_keeps_the_ones_found_before(tool_type, policy):
    tools = {name: tool(name, tool_type=tool_type) for name in ("inventory", "mapping")}
    install_tool_discovery(tools, **policy)
    search = tools["tool_search"]
    search.run({"names": ["inventory"]})
    generation = search.metadata["discovery_state"]["generation"]

    assert search.run({"query": "zqxvunknown"})["matched_count"] == 0
    assert search.run({"names": ["inventory"], "offset": 1})["tools"] == []
    assert set(names(tools)) == {"tool_search", "inventory"}
    assert search.metadata["discovery_state"]["generation"] == generation

    search.run({"names": ["mapping"]})
    assert set(names(tools)) == {"tool_search", "inventory", "mapping"}
    assert search.metadata["discovery_state"]["generation"] == generation + 1


@pytest.mark.parametrize(
    ("tool_type", "policy"),
    [("builtin", {"defer_builtin_schemas": True}), ("mcp", {"declared_tool_limit": 128})],
)
def test_the_tools_found_longest_ago_make_room_and_the_model_is_told(tool_type, policy):
    from alysis_code.agent.tool_discovery import SEARCH_RESULT_MAX_TOOLS

    # Descriptions in more than one script: the room is measured, not the number of letters.
    texts = ("Look at a picture. ", "Προβολή εικόνας. ", "画像を見る。")
    tools = {
        f"step_{i:02d}": tool(f"step_{i:02d}", texts[i % 3], tool_type=tool_type) for i in range(40)
    }
    install_tool_discovery(tools, **policy)
    search = tools["tool_search"]
    for i in range(SEARCH_RESULT_MAX_TOOLS):
        search.run({"names": [f"step_{i:02d}"]})
    # Found again, so it is the latest now and the next search doesn't take it away.
    search.run({"names": ["step_00"]})
    result = search.run({"names": ["step_30"]})
    loaded = set(names(tools)) - {"tool_search"}
    assert len(loaded) == SEARCH_RESULT_MAX_TOOLS
    assert {"step_00", "step_30"} <= loaded and "step_01" not in loaded
    assert "no longer loaded: step_01." in result["guidance"]


def test_tools_found_before_stay_only_within_the_sessions_schema_budget():
    from alysis_code.context.tool_schema_budgeter import tool_schema_token_total

    tools = {
        f"step_{i}": tool(f"step_{i}", "Reference text. " * 60, tool_type="builtin")
        for i in range(30)
    }
    budget = 1_500
    install_tool_discovery(tools, eager_schema_budget_tokens=budget)
    for i in range(30):
        tools["tool_search"].run({"names": [f"step_{i}"]})
        sent = [t.as_openai_tool() for t in tools.values() if t.name in names(tools)]
        assert tool_schema_token_total(sent) <= budget
    assert len(names(tools)) > 2


def test_discovery_rebuild_uses_the_new_filtered_catalog_and_handler():
    scope = ("test-route", "readonly", False)
    old = {name: tool(name) for name in ("retained", "changed", "removed")}
    install_tool_discovery(old, defer_builtin_schemas=True, scope=scope)
    old["tool_search"].run({"names": ["retained", "changed", "removed"]})

    fresh = {
        "retained": replace(tool("retained"), run=lambda _: {"new_handler": True}),
        "changed": tool("changed", "Changed schema description"),
        "new": tool("new"),
    }
    install_tool_discovery(fresh, defer_builtin_schemas=True, scope=scope, previous_tools=old)
    assert set(names(fresh)) == {"tool_search", "retained"}
    assert fresh["retained"].run({}) == {"new_handler": True}
    with pytest.raises(ValueError, match="unavailable"):
        fresh["tool_search"].run({"names": ["removed"]})

    switched = {"retained": tool("retained")}
    install_tool_discovery(
        switched,
        defer_builtin_schemas=True,
        scope=("other-route", "readonly", False),
        previous_tools=fresh,
    )
    assert names(switched) == ["tool_search"]


def test_search_supports_unicode_and_keeps_existing_discovery_entrypoints():
    tools = {
        "alpha": tool("alpha", "Αποθήκη 日本語"),
        "existing_discovery": tool("existing_discovery", tool_discovery_entrypoint=True),
    }
    install_tool_discovery(tools)
    assert set(names(tools)) == {"tool_search", "existing_discovery"}
    assert tools["tool_search"].run({"query": "日本語"})["tools"][0]["name"] == "alpha"
    # A script written without spaces still matches part of a word.
    assert tools["tool_search"].run({"query": "日本"})["tools"][0]["name"] == "alpha"


def test_loaded_schema_reaches_next_model_request_in_same_turn(tmp_path, monkeypatch):
    class RecordingClient(_Client):
        def __init__(self):
            super().__init__(
                [
                    _response(
                        ToolCall(id="find", name="tool_search", arguments={"query": "Inventory"})
                    ),
                    _response(ToolCall(id="lookup", name="connected_inventory", arguments={})),
                    LLMResponse(content="Inventory checked.", tool_calls=[], raw={}),
                ]
            )
            self.schemas = []

        def chat(self, **kwargs):
            self.schemas.append(copy.deepcopy(kwargs.get("tools")))
            return super().chat(**kwargs)

    client = RecordingClient()
    session = _session(tmp_path, monkeypatch, client)
    session.tools["connected_inventory"] = tool("connected_inventory")
    install_tool_discovery(session.tools)
    try:
        assert session.run_turn("Look up the inventory using the connected tools.") == 0
        request_names = [{t["function"]["name"] for t in schemas} for schemas in client.schemas]
        assert "connected_inventory" not in request_names[0]
        assert "tool_search" in request_names[0]
        assert "connected_inventory" in request_names[1]
        assert "connected_inventory" in {t["function"]["name"] for t in session.tool_list}
    finally:
        session.close()


def test_the_reader_a_long_result_names_is_offered_with_it(tmp_path, monkeypatch):
    """Shown only the start of a result and no tool for the rest, a model answers from the start."""

    class RecordingClient(_Client):
        schemas: list = []

        def chat(self, **kwargs):
            self.schemas.append({t["function"]["name"] for t in kwargs.get("tools") or ()})
            return super().chat(**kwargs)

    client = RecordingClient(
        [
            _response(ToolCall(id="short", name="connected_short", arguments={})),
            _response(ToolCall(id="long", name="connected_long", arguments={})),
            LLMResponse(content="Read.", tool_calls=[], raw={}),
        ]
    )
    client.schemas = []
    session = _session(tmp_path, monkeypatch, client)
    session.tools["connected_short"] = tool("connected_short")
    session.tools["connected_long"] = replace(
        tool("connected_long"), run=lambda _: {"text": "Σελίδα " * 20_000}
    )
    install_tool_discovery(session.tools, defer_builtin_schemas=True)
    try:
        assert session.run_turn("Read all of it.") == 0
        offered = ["session_artifact_read" in names for names in client.schemas[:3]]
        assert offered == [False, False, True]
    finally:
        session.close()


def test_private_retention_engages_when_schema_is_loaded_not_merely_registered(
    tmp_path, monkeypatch
):
    class Client(_Client):
        def __init__(self):
            super().__init__(
                [
                    _response(
                        ToolCall(
                            id="find",
                            name="tool_search",
                            arguments={"names": ["private_inventory"]},
                        )
                    ),
                    _response(ToolCall(id="private", name="private_inventory", arguments={})),
                    LLMResponse(content="Inventory checked.", tool_calls=[], raw={}),
                ]
            )
            self.streams = []

        def chat(self, **kwargs):
            self.streams.append(kwargs["stream"])
            if len(self.streams) == 3:
                assert "PRIVATE_RECORD_49" in str(kwargs["messages"])
            return super().chat(**kwargs)

    client = Client()
    session = _session(tmp_path, monkeypatch, client)
    session.stream = True
    private = replace(
        tool("private_inventory", ephemeral_io=True), run=lambda _: {"value": "PRIVATE_RECORD_49"}
    )
    session.tools["private_inventory"] = private
    install_tool_discovery(session.tools)
    try:
        assert session.run_turn("Read connected inventory.") == 0
        assert client.streams == [True, False, False]
        assert "PRIVATE_RECORD_49" not in str(session.messages)
        assert "PRIVATE_RECORD_49" not in session.store.path.read_text()
    finally:
        session.close()


def test_results_name_each_tool_and_its_inputs_without_repeating_full_schemas():
    schema = {
        "type": "object",
        "properties": {"query": {"type": "string", "description": "x" * 4000}, "page": {}},
        "required": ["query"],
        "additionalProperties": False,
    }
    tools = {
        "mcp__github__search_repositories": ToolDef(
            name="mcp__github__search_repositories",
            description="Search repositories. " + "Long reference text. " * 200,
            parameters=schema,
            run=lambda _: {},
            metadata={"tool_type": "mcp"},
        )
    }
    install_tool_discovery(tools)
    found = tools["tool_search"].run({"query": "repositories"})["tools"]
    assert found == [
        {
            "name": "mcp__github__search_repositories",
            "description": found[0]["description"],
            "inputs": ["query", "page"],
            "required": ["query"],
        }
    ]
    assert len(found[0]["description"]) <= 280
    assert "x" * 100 not in str(found)
    # The full schema still reaches the model as a normal tool.
    assert set(names(tools)) == {"tool_search", "mcp__github__search_repositories"}


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("repositories", "mcp__code__list_repository"),
        ("updated issues", "mcp__tracker__issue_updates"),
        ("Αρχεία", "mcp__drive__find_files"),
        ("αρχειο", "mcp__drive__find_files"),
        ("listRepositories", "mcp__code__list_repository"),
    ],
)
def test_search_matches_words_with_other_endings_in_any_language(query, expected):
    tools = {
        "mcp__code__list_repository": tool("mcp__code__list_repository", "One repository"),
        "mcp__tracker__issue_updates": tool("mcp__tracker__issue_updates", "Recent update"),
        "mcp__drive__find_files": tool("mcp__drive__find_files", "Βρίσκει ένα αρχείο"),
        "mcp__mail__send": tool("mcp__mail__send", "Sends a message"),
    }
    install_tool_discovery(tools)
    result = tools["tool_search"].run({"query": query})
    assert result["tools"][0]["name"] == expected
    assert "mcp__mail__send" not in [entry["name"] for entry in result["tools"]]


def test_words_found_in_few_tools_outrank_words_found_in_most():
    tools = {
        f"mcp__app__tool_{i}": tool(f"mcp__app__tool_{i}", "Reads the account data")
        for i in range(8)
    }
    tools["mcp__app__invoices"] = tool("mcp__app__invoices", "Lists invoices for the account")
    install_tool_discovery(tools)
    result = tools["tool_search"].run({"query": "the account invoices", "limit": 1})
    assert result["tools"][0]["name"] == "mcp__app__invoices"


def test_discovery_says_which_apps_are_connected_before_any_search():
    tools = {
        **{f"mcp__github__t{i}": tool(f"mcp__github__t{i}") for i in range(3)},
        "mcp__hub_gmail__fetch": tool("mcp__hub_gmail__fetch"),
        "mcp__custom_acme__lookup": tool("mcp__custom_acme__lookup"),
    }
    install_tool_discovery(tools)
    description = tools["tool_search"].description
    assert "github (3)" in description
    assert "hub gmail (1)" in description
    assert "custom acme (1)" in description
    assert "rather than its website" in description


@pytest.mark.parametrize(
    ("query", "named"),
    [
        (
            "computer browser navigate observe type click",
            {"mcp__computer__browser_navigate", "mcp__computer__browser_click"},
        ),
        ("browser_navigate", {"mcp__computer__browser_navigate"}),
        ("navegar navigate", {"mcp__computer__browser_navigate"}),
    ],
)
def test_a_search_says_which_tools_it_names_were_offered_from_the_start(query, named):
    # The owl already had its browser's open and click tools; it searched for them by name and
    # heard only of five others, so it concluded it couldn't open a page. A search now also says
    # which of the tools its words name it already has.
    mention = "Opens, observes, types and clicks in the page of your browser on your computer."
    tools = {
        "mcp__computer__browser_navigate": tool(
            "mcp__computer__browser_navigate", "Open an address.", schema_up_front=True
        ),
        "mcp__computer__browser_click": tool(
            "mcp__computer__browser_click", "Press an element.", schema_up_front=True
        ),
        "mcp__computer__computer_scroll": tool(
            "mcp__computer__computer_scroll", "Scroll the screen.", schema_up_front=True
        ),
        **{
            f"mcp__computer__browser_{word}": tool(f"mcp__computer__browser_{word}", mention)
            for word in ("visual_click", "history", "check", "download", "hover", "wait")
        },
    }
    install_tool_discovery(tools)
    result = tools["tool_search"].run({"query": query})
    listed = [entry["name"] for entry in result.get("already_available", [])]
    offered = set(listed)
    # Best named first; a word the query shares with a tool's name ("computer") names it too.
    assert named <= offered and set(listed[: len(named)]) == named
    # The search itself still returns only tools it had to load.
    assert not {entry["name"] for entry in result["tools"]} & offered
    assert "already_available" not in tools["tool_search"].run({"query": "download"})


def owl_catalog_with(action: str, description: str, *, offered: bool):
    """An owl's host catalog larger than its up-front budget, with ``action`` among the rest."""
    tools = {}
    for index in range(53):
        other = f"owl_action_{index:02d}"
        name = f"mcp__agents__{other}"
        tools[name] = tool(
            name,
            f"Owl operation {index}: manage this owl's settings, routines or files.",
            schema_up_front=True,
            mcp_server_id="agents",
            host_mcp_tool=other,
        )
    name = f"mcp__agents__{action}"
    tools[name] = tool(
        name, description, schema_up_front=True, mcp_server_id="agents", host_mcp_tool=action
    )
    if offered:
        # Put it first in the host's order, so it goes up front.
        tools = {name: tools.pop(name), **tools}
    return tools


def owl_catalog_with_app_settings(*, offered: bool):
    return owl_catalog_with(
        "app_settings",
        "The app's own settings: appearance, language and more. places: where something is in "
        "the app, by its real name.",
        offered=offered,
    )


@pytest.mark.parametrize("offered", [False, True])
@pytest.mark.parametrize("query", ["app_settings", "app_settings places", "app settings"])
def test_an_owl_reaches_app_settings_by_the_name_its_rules_give(offered, query):
    # The owl rules send every owl to app_settings for where something is in the app, through
    # tool_search when it did not go up front: searching its name must find it either way.
    name = "mcp__agents__app_settings"
    tools = owl_catalog_with_app_settings(offered=offered)
    install_tool_discovery(tools, compact_owl_catalog=True)
    assert tools[name].metadata["schema_up_front"] is offered
    result = tools["tool_search"].run({"query": query})
    if offered:
        assert [entry["name"] for entry in result["already_available"]][:1] == [name]
    else:
        assert [entry["name"] for entry in result["tools"]][:1] == [name]
        assert tools[name].metadata["schema_loaded"]


def _log(kind, **payload):
    return {"type": kind, "payload": payload}


def _search_result(*names):
    return _log("tool_result", name="tool_search", result={"tools": [{"name": n} for n in names]})


def _reopened(tools, **policy):
    from types import SimpleNamespace

    install_tool_discovery(tools, **policy)
    written = []
    session = SimpleNamespace(
        tools=tools,
        tool_list=_registered_tool_schema_list(tools, None),
        store=SimpleNamespace(append=lambda kind, payload: written.append(_log(kind, **payload))),
    )
    return session, written


@pytest.mark.parametrize(
    ("tool_type", "policy"),
    [
        ("builtin", {"defer_builtin_schemas": True}),
        ("mcp", {"declared_tool_limit": 128}),
        ("mcp", {}),
    ],
)
def test_a_reopened_chat_goes_on_with_the_tools_it_had_found(tool_type, policy):
    from alysis_code.agent.tool_discovery import restore_found_tools

    def catalog():
        return {
            name: tool(name, tool_type=tool_type) for name in ("inventory", "προβολή", "mapping")
        }

    events = [
        _search_result("inventory", "gone_since"),
        _log("tool_call", name="προβολή", arguments={}),
        _log("tool_call", name="not_registered", arguments={}),
    ]
    session, written = _reopened(catalog(), **policy)
    assert restore_found_tools(session, events) == ["προβολή", "inventory"]
    expected = {"tool_search", "inventory", "προβολή"}
    assert set(names(session.tools)) == expected
    assert {schema["function"]["name"] for schema in session.tool_list} == expected

    # Reopened once more, now from the log of the chat that went on.
    again, _ = _reopened(catalog(), **policy)
    restore_found_tools(again, written)
    assert set(names(again.tools)) == expected
    # A search afterwards keeps them, as in a chat that was never closed.
    again.tools["tool_search"].run({"names": ["mapping"]})
    assert set(names(again.tools)) == expected | {"mapping"}


def test_a_reopened_chat_finds_nothing_in_a_log_without_searches_or_after_clearing():
    from alysis_code.agent.tool_discovery import restore_found_tools

    for events in (
        [],
        [None, _log("tool_result", name="tool_search", result="Σφάλμα")],
        [_search_result("inventory"), _log("conversation_cleared", trigger="user_command")],
    ):
        session, written = _reopened({"inventory": tool("inventory")})
        assert restore_found_tools(session, events) == []
        assert names(session.tools) == ["tool_search"] and written == []


def test_a_reopened_chat_stays_within_the_sessions_schema_budget_and_keeps_the_latest():
    from alysis_code.agent.tool_discovery import restore_found_tools

    tools = {
        f"step_{i}": tool(f"step_{i}", "Κείμενο αναφοράς. " * 60, tool_type="builtin")
        for i in range(30)
    }
    session, _ = _reopened(tools, eager_schema_budget_tokens=2_500)
    restored = restore_found_tools(session, [_search_result(f"step_{i}") for i in range(30)])
    assert restored and restored == [f"step_{29 - i}" for i in range(len(restored))]
    assert tool_schema_token_total(session.tool_list) <= 2_500


def test_a_new_engine_offers_the_tools_the_chat_had_found(tmp_path, monkeypatch):
    """After Stop the desktop app may go on with a new engine, which reads the chat's log."""

    class RecordingClient(_Client):
        prefers_deferred_tool_schemas = True

        def __init__(self, responses):
            super().__init__(responses)
            self.offered = []

        def chat(self, **kwargs):
            self.offered.append({schema["function"]["name"] for schema in kwargs["tools"]})
            return super().chat(**kwargs)

    config = AppConfig(model="test-model", routing_mode="code_only", skills_enabled=False)
    monkeypatch.setattr(stdio_bridge, "load_config", lambda: config)

    workspace = tmp_path / "έργο"
    workspace.mkdir()

    def run(client, message, resume=None):
        monkeypatch.setattr(session_module, "_make_session_llm_client", lambda **_kwargs: client)
        out = io.StringIO()
        bridge = stdio_bridge.StdioBridge(
            stdout=out,
            create_session_fn=lambda **kwargs: session_module.create_session(
                **{**kwargs, "api_key_override": "unused-local-key"}, enable_compaction=False
            ),
        )
        try:
            created = _send_bridge_request(
                bridge, out, "session.create", {"workspace": str(workspace), "mode": "review"}
            )
            assert created["ok"] is True, created
            session_id = created["result"]["session_id"]
            if resume:
                resumed = _send_bridge_request(
                    bridge,
                    out,
                    "session.resume",
                    {"session_id": session_id, "target_session_id": resume},
                )
                assert resumed["ok"] is True, resumed
            sent = _send_bridge_request(
                bridge, out, "chat.send", {"session_id": session_id, "message": message}
            )
            assert sent["ok"] is True, sent
            _wait_for_job_workers(bridge)
            return session_id
        finally:
            bridge.close()

    def answer(text):
        return LLMResponse(content=text, tool_calls=[], raw={})

    first = RecordingClient(
        [
            _response(
                ToolCall(id="f", name="tool_search", arguments={"names": ["shell_background"]})
            ),
            answer("Έτοιμο."),
        ]
    )
    chat = run(first, "Ξεκίνα τον διακομιστή.")
    assert "shell_background" not in first.offered[0]
    assert "shell_background" in first.offered[1]

    # Twice: the second new engine reads the log the first one wrote.
    for _ in range(2):
        later = RecordingClient([answer("Τρέχει.")])
        chat = run(later, "Ξεκίνα τον πάλι.", resume=chat)
        assert "shell_background" in later.offered[0]


@pytest.mark.parametrize("offered", [False, True])
@pytest.mark.parametrize("query", ["hide_secret", "hide a password"])
def test_an_owl_reaches_hide_secret_by_the_name_its_rules_give(offered, query):
    # The owl rules send an owl to hide_secret, through tool_search when it did not go up front,
    # as soon as the person writes a password in the chat: searching for it must find it.
    name = "mcp__agents__hide_secret"
    tools = owl_catalog_with(
        "hide_secret",
        "Hide a password, code, key or card number the person wrote to you, for good, everywhere "
        "this chat is kept. text: exactly the secret as they wrote it, nothing around it.",
        offered=offered,
    )
    install_tool_discovery(tools, compact_owl_catalog=True)
    assert tools[name].metadata["schema_up_front"] is offered
    result = tools["tool_search"].run({"query": query})
    if offered:
        assert [entry["name"] for entry in result["already_available"]][:1] == [name]
    else:
        assert [entry["name"] for entry in result["tools"]][:1] == [name]
        assert tools[name].metadata["schema_loaded"]
