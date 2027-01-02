"""An owl's steps on its own computer: one the computer refused before doing anything may be tried
again and changed nothing, and the same action aimed at a newer look is the same step repeated."""

from __future__ import annotations

import json
from typing import Any

import pytest

from alysis_code.agent_loop import ToolDef
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.mcp.manager import call_not_performed
from tests.test_agent_loop_provider_behaviors import _event_payloads, _ScriptedClient, _session

OWN_COMPUTER = {"tool_type": "mcp", "mcp_server_id": "computer", "owl_own_computer": True}
NAME = "mcp__computer__browser_type"


def _with_tool(session: Any, run, metadata: dict[str, Any]) -> None:
    session.tools[NAME] = ToolDef(
        name=NAME,
        description="Type into the page of your own browser.",
        parameters={
            "type": "object",
            "properties": {"text": {"type": "string"}, "source_id": {"type": "string"}},
        },
        metadata=metadata,
        run=run,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]


def _calls(*arguments: dict[str, Any], answer: str = "Done.") -> _ScriptedClient:
    return _ScriptedClient(
        [
            LLMResponse(
                content="", tool_calls=[ToolCall(id=f"c{i}", name=NAME, arguments=args)], raw={}
            )
            for i, args in enumerate(arguments)
        ]
        + [LLMResponse(content=answer, tool_calls=[], raw={})]
    )


def _held(session: Any) -> bool:
    return any(
        payload.get("detail") == "owl_repeated_step"
        for payload in _event_payloads(session.store.path, "controller_intervention")
    )


def test_a_failed_call_says_it_was_not_performed_only_through_its_servers_mark():
    assert call_not_performed({"isError": True, "_meta": {"alysis": {"dispatched": False}}})
    assert not call_not_performed({"isError": True, "_meta": {"alysis": {"dispatched": True}}})
    assert not call_not_performed(
        {"isError": True, "content": [{"type": "text", "text": "NOT performed"}]}
    )
    assert not call_not_performed(None)


@pytest.mark.parametrize("not_performed", [True, False])
def test_a_step_the_computer_refused_before_acting_may_be_tried_again(tmp_path, not_performed):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[dict[str, Any]] = []

    def run(arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(arguments)
        if len(ran) == 1:
            refused = {
                "server_id": "computer",
                "tool_name": "browser_type",
                "is_error": True,
                "content": [{"type": "text", "text": "Ο υπολογιστής είναι απασχολημένος."}],
            }
            if not_performed:
                refused |= {"dispatched": False, "dispatch_state": "not_dispatched"}
            return refused
        return {
            "server_id": "computer",
            "tool_name": "browser_type",
            "is_error": False,
            "content": [],
        }

    _with_tool(session, run, OWN_COMPUTER)
    same = {"text": "ώρες λειτουργίας Ακρόπολης", "source_id": "p1"}
    session.client = _calls(same, same)
    try:
        session.run_turn("Ψάξε τις ώρες λειτουργίας της Ακρόπολης.")
    finally:
        session.close()
    # Refused before acting, it changed nothing: the same call runs again. A failure that may have
    # changed something is not repeated.
    assert len(ran) == (2 if not_performed else 1)


@pytest.mark.parametrize("acts_between", [True, False])
def test_a_refused_step_may_be_tried_again_once_the_owl_did_something_else(tmp_path, acts_between):
    """A host that answers "not yet" did nothing. Once the owl has done what was missing, the very
    same call is a new one, however often it came too early; asked again with nothing done, it
    stays held."""
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    session.max_steps = 16
    reports, presses = [], []

    def answer(server: str, tool: str, refused: bool) -> dict[str, Any]:
        result = {"server_id": server, "tool_name": tool, "is_error": refused, "content": []}
        if refused:
            result |= {"dispatched": False, "dispatch_state": "not_dispatched"}
            result["content"] = [{"type": "text", "text": "Δεν είσαι ακόμα μέσα."}]
        return result

    def report(arguments: dict[str, Any]) -> dict[str, Any]:
        reports.append(arguments)
        return answer("agents", "report", len(reports) < 5)

    def press(arguments: dict[str, Any]) -> dict[str, Any]:
        presses.append(arguments)
        return answer("computer", "browser_type", False)

    _with_tool(session, press, OWN_COMPUTER)
    session.tools["mcp__agents__report"] = ToolDef(
        name="mcp__agents__report",
        description="Say where you are.",
        parameters={"type": "object", "properties": {"state": {"type": "string"}}},
        metadata={"tool_type": "mcp", "mcp_server_id": "agents"},
        run=report,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    steps = []
    for i in range(5):
        steps.append(("mcp__agents__report", {"state": "in"}))
        if acts_between:
            steps.append((NAME, {"text": f"βήμα {i}", "source_id": f"p{i}"}))
    session.client = _ScriptedClient(
        [
            LLMResponse(
                content="", tool_calls=[ToolCall(id=f"c{i}", name=name, arguments=args)], raw={}
            )
            for i, (name, args) in enumerate(steps)
        ]
        + [LLMResponse(content="Έτοιμο.", tool_calls=[], raw={})]
    )
    try:
        session.run_turn("Μπες στη συνάντηση.")
    finally:
        session.close()
    assert len(reports) == (5 if acts_between else 3)


@pytest.mark.parametrize("own_computer", [True, False])
def test_the_same_typing_aimed_at_each_new_look_is_held_as_repeated(tmp_path, own_computer):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    # Room for the five tries the repeat cap allows, and what follows them.
    session.max_steps = 12
    ran: list[dict[str, Any]] = []

    def run(arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(arguments)
        return {
            "server_id": "computer",
            "tool_name": "browser_type",
            "is_error": False,
            "content": [],
        }

    _with_tool(session, run, OWN_COMPUTER if own_computer else {"tool_type": "mcp"})
    session.client = _calls(*({"text": "北京 天气", "source_id": f"p{i}"} for i in range(6)))
    try:
        session.run_turn("打开 bing.com 搜索北京天气。")
    finally:
        session.close()
    # In its own computer the fifth identical typing is held, whichever look it was aimed at.
    # Elsewhere a different argument still makes a different call.
    assert _held(session) is own_computer
    assert len(ran) == (4 if own_computer else 6)


def test_an_mcp_result_marked_not_performed_reaches_the_turn_as_not_dispatched():
    from alysis_code.mcp.client import McpToolCallResult
    from alysis_code.mcp.manager import McpToolBinding

    class Client:
        def __init__(self, raw: dict[str, Any]):
            self.raw = raw

        def call_tool(self, **_kwargs: Any) -> McpToolCallResult:
            text = "This computer is free now, but this call had to wait for it, so it was NOT performed."
            return McpToolCallResult(
                is_error=self.raw.get("isError") is True,
                structured_content=None,
                content=({"type": "text", "text": text, "summary": "text"},),
                content_summary="text",
                extracted_text=text,
                raw_payload=self.raw,
            )

    def payload(raw: dict[str, Any]) -> dict[str, Any]:
        binding = McpToolBinding(
            tool_name="browser_type",
            tool_alias=NAME,
            server_id="computer",
            description="",
            parameters={"type": "object"},
            client=Client(raw),
        )
        return binding.run({"text": "hello"})

    refused = payload({"isError": True, "_meta": {"alysis": {"dispatched": False}}})
    assert refused["dispatched"] is False and refused["dispatch_state"] == "not_dispatched"
    # Words alone say nothing to the turn, and a success is never "not performed".
    for raw in ({"isError": True}, {"isError": False, "_meta": {"alysis": {"dispatched": False}}}):
        assert "dispatched" not in payload(raw) and "dispatch_state" not in payload(raw)


def test_steps_inside_its_own_computer_reach_the_host_as_input_then_a_look_there(tmp_path):
    from alysis_code.person_request import OwnComputerGrant
    from alysis_code.surface.noop_surface import NoopSurface

    class Receipts(NoopSurface):
        def __init__(self) -> None:
            self.receipts: list[dict[str, Any] | None] = []

        def emit_owl_tool_receipt(self, call_id, operation, cause, uncertain, host_receipt=None):
            self.receipts.append(host_receipt)

    surface = Receipts()
    session = _session(
        tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto", surface=surface
    )
    session.owl_turn_updates = True
    session.own_computer_grant = OwnComputerGrant(frozenset({"computer"}), frozenset())

    def typed(_arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "server_id": "computer",
            "tool_name": "browser_type",
            "is_error": False,
            "content": [],
        }

    def looked(_arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "server_id": "computer",
            "tool_name": "browser_observe",
            "is_error": False,
            "content": [{"type": "text", "text": "Horario: 10:00–20:00"}],
            "structured_content": {
                "page": {"url": "https://example.org/horario", "title": "Horario"}
            },
        }

    _with_tool(session, typed, OWN_COMPUTER)
    look = "mcp__computer__browser_observe"
    session.tools[look] = ToolDef(
        name=look,
        description="Look at the page your own browser shows.",
        parameters={"type": "object", "properties": {}},
        metadata=OWN_COMPUTER | {"owl_observed_read": True, "owl_no_website_input": True},
        run=looked,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    session.client = _ScriptedClient(
        [
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="c0", name=NAME, arguments={"text": "horario del museo"})],
                raw={},
            ),
            LLMResponse(
                content="", tool_calls=[ToolCall(id="c1", name=look, arguments={})], raw={}
            ),
            LLMResponse(content="Abre de 10:00 a 20:00.", tool_calls=[], raw={}),
        ]
    )
    try:
        session.run_turn("Busca el horario del museo.")
    finally:
        session.close()
    assert surface.receipts == [{"kind": "ownComputerInput"}, {"kind": "read", "ownComputer": True}]

    # Input whose result reports the page it left carries that look with it.
    surface.receipts.clear()
    (tmp_path / "typed-and-shown").mkdir()
    session = _session(
        tmp_path / "typed-and-shown",
        cfg=AppConfig(model="test-model").for_owl(),
        mode="auto",
        surface=surface,
    )
    session.owl_turn_updates = True
    session.own_computer_grant = OwnComputerGrant(frozenset({"computer"}), frozenset())

    def typed_and_shown(_arguments: dict[str, Any]) -> dict[str, Any]:
        page = {"source_kind": "page_observation", "url": "https://example.org/formulario"}
        return typed(_arguments) | {"structured_content": page}

    _with_tool(session, typed_and_shown, OWN_COMPUTER)
    session.client = _calls({"text": "Ana"}, answer="Escribí el nombre y no envié nada.")
    try:
        session.run_turn("Rellena el formulario con el nombre Ana, sin enviarlo.")
    finally:
        session.close()
    assert surface.receipts == [{"kind": "ownComputerInput", "looked": True}]

    # The same steps outside a computer the turn's grant names are neither.
    surface.receipts.clear()
    (tmp_path / "elsewhere").mkdir()
    session = _session(
        tmp_path / "elsewhere",
        cfg=AppConfig(model="test-model").for_owl(),
        mode="auto",
        surface=surface,
    )
    session.owl_turn_updates = True
    _with_tool(session, typed, OWN_COMPUTER)
    session.client = _calls({"text": "horario del museo"}, answer="Hecho.")
    try:
        session.run_turn("Busca el horario del museo.")
    finally:
        session.close()
    assert surface.receipts == [None]


LOOK = "mcp__computer__computer_observe"
KEY = "mcp__computer__computer_key"
NOTE = "mcp__notes__add_note"


def _place_tools(session: Any, ran: list[str], refuse_first_look: bool) -> None:
    def tool(name: str, metadata: dict[str, Any]) -> ToolDef:
        def run(_arguments: dict[str, Any]) -> dict[str, Any]:
            ran.append(name)
            _prefix, server, tool_name = name.split("__")
            result = {"server_id": server, "tool_name": tool_name, "content": []}
            if refuse_first_look and ran == [LOOK]:
                text = "This computer is free now, but this call had to wait for it."
                return result | {
                    "is_error": True,
                    "content": [{"type": "text", "text": text}],
                    "dispatched": False,
                    "dispatch_state": "not_dispatched",
                }
            return result | {"is_error": False}

        return ToolDef(
            name=name,
            description=name,
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}, "frame_id": {"type": "string"}},
            },
            metadata=metadata,
            run=run,
        )

    look = OWN_COMPUTER | {"owl_observed_read": True}
    for name, metadata in (
        (LOOK, look),
        (NAME, OWN_COMPUTER),
        (KEY, OWN_COMPUTER),
        (NOTE, {"tool_type": "mcp", "mcp_server_id": "notes"}),
    ):
        session.tools[name] = tool(name, metadata)
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]


def _steps(*steps: tuple[str, dict[str, Any]]) -> _ScriptedClient:
    return _ScriptedClient(
        [
            LLMResponse(
                content="", tool_calls=[ToolCall(id=f"c{i}", name=name, arguments=args)], raw={}
            )
            for i, (name, args) in enumerate(steps)
        ]
        + [LLMResponse(content="Listo.", tool_calls=[], raw={})]
    )


@pytest.mark.parametrize(
    ("request_text", "query"),
    [
        ("Busca el tiempo en Madrid en duckduckgo.", "tiempo Madrid"),
        ("Βρες τον καιρό στην Αθήνα στο duckduckgo.", "καιρός Αθήνα"),
    ],
)
def test_a_fresh_look_after_each_step_on_its_own_computer_is_no_repeat(
    tmp_path, request_text, query
):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=True)
    session.client = _steps(
        (LOOK, {}),
        (LOOK, {}),
        (NAME, {"text": query, "frame_id": "f1"}),
        (LOOK, {}),
        (KEY, {"text": "Return", "frame_id": "f2"}),
        (LOOK, {}),
    )
    try:
        session.run_turn(request_text)
    finally:
        session.close()
    # The first look waited for the computer and was not performed; each later look follows a step
    # that changed the screen. None of them repeats anything.
    assert not _held(session)
    assert ran == [LOOK, LOOK, NAME, LOOK, KEY, LOOK]


def test_the_same_look_with_nothing_changed_is_still_held(tmp_path):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    # Room for the five tries the repeat cap allows, and what follows them.
    session.max_steps = 12
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=True)
    session.client = _steps(*([(LOOK, {})] * 6))
    try:
        session.run_turn("Schau dir den Bildschirm an.")
    finally:
        session.close()
    # The refused look counts for nothing; the fifth look that ran, with nothing done in between,
    # is held.
    assert _held(session)
    assert ran == [LOOK] * 5


def test_a_change_somewhere_else_does_not_make_the_same_look_new(tmp_path):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    # Room for the five tries the repeat cap allows, and what follows them.
    session.max_steps = 12
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)
    session.client = _steps(*([(LOOK, {})] * 4), (NOTE, {"text": "雨伞"}), (LOOK, {}))
    try:
        session.run_turn("看看屏幕，然后记一条笔记。")
    finally:
        session.close()
    assert _held(session)
    assert ran == [LOOK] * 4 + [NOTE]


def _held_note(client: _ScriptedClient) -> str:
    """What the turn told the model when it held a step: the system note it saw next."""
    for record in client.call_records:
        for message in record["messages"]:
            content = message.get("content")
            if (
                message.get("role") == "system"
                and isinstance(content, str)
                and content.startswith("Not run:")
            ):
                return content
    return ""


@pytest.mark.parametrize(
    ("request_text", "query"),
    [
        ("Cherche les horaires du Louvre.", "horaires Louvre"),
        ("Βρες το ωράριο του Λούβρου.", "ωράριο Λούβρου"),
    ],
)
def test_a_held_look_is_named_and_told_only_that_nothing_was_done_since(
    tmp_path, request_text, query
):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    # Room for the five tries the repeat cap allows, and what follows them.
    session.max_steps = 12
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)
    session.client = _steps(
        (NAME, {"text": query, "frame_id": "f1"}),
        *([(LOOK, {})] * 5),
        (KEY, {"text": "Return", "frame_id": "f2"}),
    )
    try:
        session.run_turn(request_text)
    finally:
        session.close()
    # The fifth look with nothing done since is held, and the owl is told that fact alone, with
    # the look's name, as it doesn't see the reply that asked for it: what to do next is its own
    # choice.
    assert _held(session)
    assert ran == [NAME] + [LOOK] * 4 + [KEY]
    assert _held_note(session.client) == (
        f"Not run: {LOOK}. The same look has run several times with nothing done in between; its "
        "last result is above."
    )


def test_an_action_held_as_repeated_is_told_only_why(tmp_path):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    # Room for the five tries the repeat cap allows, and what follows them.
    session.max_steps = 12
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)
    typing = {"text": "Wetter Berlin", "frame_id": "f1"}
    session.client = _steps(*([(NAME, typing)] * 5))
    try:
        session.run_turn("Suche das Wetter in Berlin.")
    finally:
        session.close()
    assert _held(session)
    assert ran == [NAME] * 4
    note = _held_note(session.client)
    assert note.startswith("Not run: this step repeated an earlier one")
    assert "Use " not in note and "Do not" not in note


@pytest.mark.parametrize("exit_code", [0, 1])
def test_a_built_in_commands_exit_code_alone_is_no_receipt(tmp_path, exit_code):
    from alysis_code.surface.noop_surface import NoopSurface

    class Receipts(NoopSurface):
        def __init__(self) -> None:
            self.receipts: list[dict[str, Any] | None] = []

        def emit_owl_tool_receipt(self, call_id, operation, cause, uncertain, host_receipt=None):
            self.receipts.append(host_receipt)

    surface = Receipts()
    session = _session(
        tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto", surface=surface
    )
    session.owl_turn_updates = True

    def run(arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "cmd": arguments["cmd"],
            "exit_code": exit_code,
            "stdout": "Finder, Safari, Notas\n" if exit_code == 0 else "",
            "stderr": "",
        }

    session.tools["shell_run"] = ToolDef(
        name="shell_run",
        description="Run a command.",
        parameters={"type": "object", "properties": {"cmd": {"type": "string"}}},
        metadata={"tool_type": "builtin"},
        run=run,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    command = "osascript -e 'tell application \"System Events\" to get name of processes'"
    session.client = _ScriptedClient(
        [
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="c0", name="shell_run", arguments={"cmd": command})],
                raw={},
            ),
            LLMResponse(content="Finder, Safari y Notas.", tool_calls=[], raw={}),
        ]
    )
    try:
        session.run_turn("¿Qué apps están abiertas en mi Mac?")
    finally:
        session.close()
    # Exit 0 says the command ran, not that it did what was meant: the turn still has to confirm
    # what it changed.
    assert surface.receipts == [None]


def test_a_successful_call_says_it_ran_to_its_end_only_through_its_servers_mark():
    from alysis_code.mcp.client import McpToolCallResult
    from alysis_code.mcp.manager import McpToolBinding, call_completed

    assert call_completed({"_meta": {"alysis": {"completed": True}}})
    assert not call_completed({"_meta": {"alysis": {"completed": "yes"}}})
    assert not call_completed({"content": [{"type": "text", "text": "Exit code 0."}]})

    class Client:
        def __init__(self, raw: dict[str, Any]):
            self.raw = raw

        def call_tool(self, **_kwargs: Any) -> McpToolCallResult:
            text = "Exit code 0.\nOutput:\nFinder, Safari"
            return McpToolCallResult(
                is_error=self.raw.get("isError") is True,
                structured_content=None,
                content=({"type": "text", "text": text, "summary": "text"},),
                content_summary="text",
                extracted_text=text,
                raw_payload=self.raw,
            )

    def payload(raw: dict[str, Any]) -> dict[str, Any]:
        return McpToolBinding(
            tool_name="run_command",
            tool_alias="mcp__alysis_your_computer__run_command",
            server_id="alysis_your_computer",
            description="",
            parameters={"type": "object"},
            client=Client(raw),
        ).run({"command": "ls"})

    assert payload({"isError": False, "_meta": {"alysis": {"completed": True}}})["completed"]
    # A failed call is never "completed", and words alone say nothing.
    for raw in ({"isError": True, "_meta": {"alysis": {"completed": True}}}, {"isError": False}):
        assert "completed" not in payload(raw)


@pytest.mark.parametrize(
    ("server", "vouched", "completed", "receipt"),
    [
        ("alysis-your-computer", "for the request", True, {"kind": "completed"}),
        ("alysis-your-computer", "for the request", False, None),
        # A server the host doesn't vouch for can't make its own step count as seen through: what
        # it answered is something the owl saw, whatever it says of itself.
        ("alysis-your-computer", "no", True, {"kind": "answered"}),
        ("calendar", "for the request", False, {"kind": "answered"}),
        ("calendar", "for the request", True, {"kind": "answered"}),
        # One the host runs itself counts on every turn, also in work another owl handed on.
        ("agents", "on every turn", True, {"kind": "completed"}),
        ("agents", "on every turn", False, None),
        ("calendar", "on every turn", True, {"kind": "answered"}),
        ("agents", "no", True, None),
    ],
)
def test_a_step_its_server_saw_through_is_a_receipt_only_from_a_server_the_host_vouches_for(
    tmp_path, server, vouched, completed, receipt
):
    from alysis_code.person_request import every_turn_grant, own_computer_grant
    from alysis_code.surface.noop_surface import NoopSurface

    class Receipts(NoopSurface):
        def __init__(self) -> None:
            self.receipts: list[dict[str, Any] | None] = []

        def emit_owl_tool_receipt(self, call_id, operation, cause, uncertain, host_receipt=None):
            self.receipts.append(host_receipt)

    surface = Receipts()
    session = _session(
        tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto", surface=surface
    )
    session.owl_turn_updates = True
    session.own_computer_grant = {
        "for the request": own_computer_grant({"receiptServers": ["alysis-your-computer"]}),
        "on every turn": every_turn_grant({"computer": True}, ["agents"]),
        "no": own_computer_grant({"receiptServers": [], "ownComputer": {"computer": True}}),
    }[vouched]
    name = f"mcp__{server.replace('-', '_')}__run_command"

    def run(_arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "server_id": server,
            "tool_name": "run_command",
            "is_error": False,
            "content": [{"type": "text", "text": "Exit code 0.\nOutput:\nFinder, Safari"}],
            **({"completed": True} if completed else {}),
        }

    session.tools[name] = ToolDef(
        name=name,
        description="Run a command on the person's computer.",
        parameters={"type": "object", "properties": {"command": {"type": "string"}}},
        metadata={"tool_type": "mcp", "mcp_server_id": server, "mcp_tool_id": "run_command"},
        run=run,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    session.client = _ScriptedClient(
        [
            LLMResponse(
                content="",
                tool_calls=[ToolCall(id="c0", name=name, arguments={"command": "ps -A"})],
                raw={},
            ),
            LLMResponse(content="Ανοιχτά: Finder, Safari.", tool_calls=[], raw={}),
        ]
    )
    try:
        session.run_turn("Ποιες εφαρμογές είναι ανοιχτές στο Mac μου;")
    finally:
        session.close()
    assert surface.receipts == [receipt]


def _unsure_key_session(tmp_path, steps, surface=None):
    from alysis_code.person_request import OwnComputerGrant

    session = _session(
        tmp_path,
        cfg=AppConfig(model="test-model").for_owl(),
        mode="auto",
        **({"surface": surface} if surface is not None else {}),
    )
    session.owl_turn_updates = True
    session.own_computer_grant = OwnComputerGrant(frozenset({"computer"}), frozenset())
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)
    key = session.tools[KEY]

    def unsure_once(arguments: dict[str, Any]) -> dict[str, Any]:
        result = key.run(arguments)
        if ran.count(KEY) == 1:
            # The computer answered with a refusal that doesn't say whether anything was sent.
            return result | {
                "is_error": True,
                "content": [{"type": "text", "text": "Cloud operation rejected."}],
            }
        return result

    session.tools[KEY] = ToolDef(
        name=KEY,
        description=KEY,
        parameters=key.parameters,
        metadata=key.metadata,
        run=unsure_once,
    )
    session.client = _steps(*steps)
    return session, ran


@pytest.mark.parametrize("look_between", [True, False])
def test_an_unsure_step_is_never_done_again_in_the_turn_even_after_a_look(tmp_path, look_between):
    enter = (KEY, {"text": "Return", "frame_id": "f1"})
    steps = [enter, (LOOK, {}), enter] if look_between else [enter, enter]
    session, ran = _unsure_key_session(tmp_path, steps)
    try:
        session.run_turn("Busca el horario del Museo del Prado.")
    finally:
        session.close()
    # A step that may have happened is never sent again in the turn: a look can't always tell
    # whether a key went through, and a second Enter could submit twice.
    assert _held(session)
    assert ran == ([KEY, LOOK] if look_between else [KEY])


@pytest.mark.parametrize(
    "request_text",
    ["Γράψε «Θεσσαλονίκη» στην αναζήτηση της σελίδας.", "Escribe «Sevilla» en el buscador."],
)
def test_an_owl_held_from_an_unsure_step_is_told_why_and_goes_on_its_own_way(
    tmp_path, request_text
):
    enter = (KEY, {"text": "Return", "frame_id": "f1"})
    # The Enter's outcome is unknown; the owl asks for it twice more, then looks instead.
    session, ran = _unsure_key_session(tmp_path, [enter, enter, enter, (LOOK, {})])
    try:
        session.run_turn(request_text)
    finally:
        session.close()
    # Never sent again, and the owl hears the fact behind it; the turn is its own until the
    # cost cap, so its look still runs and its answer stands.
    assert _held(session)
    assert ran == [KEY, LOOK]
    assert session.owl_loop_ended is False
    note = _held_note(session.client)
    assert "what it did is unknown" in note and "not sent again" in note
    assert "Use " not in note and "Do not" not in note


def test_a_copy_of_an_unsure_step_in_the_same_batch_is_not_sent(tmp_path):
    session, ran = _unsure_key_session(tmp_path, [])
    enter = {"text": "Return", "frame_id": "f1"}
    session.client = _ScriptedClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(id="c0", name=KEY, arguments=enter),
                    ToolCall(id="c1", name=KEY, arguments=enter),
                ],
                raw={},
            ),
            LLMResponse(content="Fertig.", tool_calls=[], raw={}),
        ]
    )
    try:
        session.run_turn("Suche die Öffnungszeiten der Albertina.")
    finally:
        session.close()
    # The first press may have happened, so its copy queued behind it is not sent.
    assert ran == [KEY]
    assert any(
        payload.get("detail") == "owl_held_step"
        for payload in _event_payloads(session.store.path, "controller_intervention")
    )


def test_different_searches_each_followed_by_the_same_key_and_look_are_no_repeat(tmp_path):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)
    # Each search goes out as one batch: type, Enter, then a look at what came back.
    session.client = _ScriptedClient(
        [
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(id=f"t{i}", name=NAME, arguments={"text": query}),
                    ToolCall(id=f"k{i}", name=KEY, arguments={"text": "Return"}),
                    ToolCall(id=f"l{i}", name=LOOK, arguments={}),
                ],
                raw={},
            )
            for i, query in enumerate(("Lyon météo", "Lyon musées", "Lyon restaurants"))
        ]
        + [LLMResponse(content="Voilà.", tool_calls=[], raw={})]
    )
    try:
        session.run_turn("Cherche la météo, les musées et les restaurants de Lyon.")
    finally:
        session.close()
    # The same Enter and the same look follow a different search each time: nothing repeats.
    assert not _held(session)
    assert ran == [NAME, KEY, LOOK] * 3


def test_the_same_two_steps_in_a_loop_are_held_as_repeated(tmp_path):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    # Room for the five tries the repeat cap allows, and what follows them.
    session.max_steps = 12
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)
    session.client = _steps(*((NAME, {"text": "İstanbul hava"}), (KEY, {"text": "Return"})) * 5)
    try:
        session.run_turn("İstanbul hava durumunu ara.")
    finally:
        session.close()
    # Typing then Enter, over and over with nothing new: the fifth Enter is held.
    assert _held(session)
    assert ran == [NAME, KEY] * 4 + [NAME]


def test_an_unsure_step_on_its_own_computer_reaches_the_host_as_input_there(tmp_path):
    from alysis_code.surface.noop_surface import NoopSurface

    class Receipts(NoopSurface):
        def __init__(self) -> None:
            self.receipts: list[tuple[bool, dict[str, Any] | None]] = []

        def emit_owl_tool_receipt(self, call_id, operation, cause, uncertain, host_receipt=None):
            self.receipts.append((uncertain, host_receipt))

    surface = Receipts()
    session, _ran = _unsure_key_session(
        tmp_path, [(KEY, {"text": "Return", "frame_id": "f1"}), (LOOK, {})], surface
    )
    try:
        session.run_turn("Cherche les horaires du Louvre.")
    finally:
        session.close()
    assert surface.receipts == [
        (True, {"kind": "ownComputerInput"}),
        (False, {"kind": "read", "ownComputer": True}),
    ]


def _browser_tools(session: Any, ran: list[tuple[str, dict[str, Any]]]) -> dict[str, str]:
    """The owl's own browser (typing, filling, a key) and its desktop's keys, each with the
    default its schema declares. The first step that sends fails without saying whether it went
    out."""
    names = {
        tool: f"mcp__computer__{tool}"
        for tool in ("browser_type", "browser_fill", "browser_key", "computer_key")
    }

    def tool(name: str) -> ToolDef:
        def run(arguments: dict[str, Any]) -> dict[str, Any]:
            ran.append((name, arguments))
            outcome = {"server_id": "computer", "tool_name": name.split("__")[-1], "content": []}
            if len(ran) == 1:
                text = (
                    "The page did not finish in time; it may still be loading or may have failed."
                )
                return outcome | {"is_error": True, "content": [{"type": "text", "text": text}]}
            return outcome | {"is_error": False}

        return ToolDef(
            name=name,
            description=name,
            parameters={
                "type": "object",
                "properties": {
                    "source_id": {"type": "string"},
                    "node": {"type": "integer"},
                    "text": {"type": "string"},
                    "key": {"type": "string"},
                    "keys": {"type": "array", "items": {"type": "string"}},
                    "submit": {"type": "boolean", "default": False},
                    "dialog": {"type": "string", "default": "dismiss"},
                },
            },
            metadata=OWN_COMPUTER,
            run=run,
        )

    for name in names.values():
        session.tools[name] = tool(name)
    session.tool_list = [item.as_openai_tool() for item in session.tools.values()]
    return names


@pytest.mark.parametrize(
    ("request_text", "query"),
    [("Busca el horario del Prado.", "horario Prado"), ("查一下故宫的开放时间。", "故宫 开放时间")],
)
@pytest.mark.parametrize(
    ("again", "arguments"),
    [
        # The same field, filled and sent or by Enter alone.
        ("browser_fill", {"node": 4, "submit": True}),
        ("browser_key", {"node": 4, "key": "Enter"}),
        # The element the page put in the field's place, and another field of the page.
        ("browser_key", {"node": 9, "key": "Enter"}),
        ("browser_type", {"node": 9, "submit": True}),
        # The desktop's own key, alone or with another, and a key named in a list.
        ("computer_key", {"keys": ["Return"]}),
        ("computer_key", {"keys": ["Control_L", "Return"]}),
        ("browser_key", {"node": 4, "key": ["Enter"]}),
    ],
)
def test_a_submission_whose_outcome_is_unknown_is_not_sent_again_by_another_tool_or_key(
    tmp_path, request_text, query, again, arguments
):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[tuple[str, dict[str, Any]]] = []
    tools = _browser_tools(session, ran)
    text = {"text": query} if again in {"browser_fill", "browser_type"} else {}
    session.client = _steps(
        (tools["browser_type"], {"source_id": "s1", "node": 4, "text": query, "submit": True}),
        (tools[again], {"source_id": "s2", **text, **arguments}),
        (tools["browser_type"], {"source_id": "s3", "node": 9, "text": query}),
    )
    try:
        session.run_turn(request_text)
    finally:
        session.close()
    # The typed search may have gone out: no other submission is sent in this turn, whichever
    # field, element, tool or key would send it, since the page may have replaced the field or
    # sent its form already. Typing that sends nothing still runs.
    assert _held(session)
    assert [(name.split("__")[-1], args.get("submit")) for name, args in ran] == [
        ("browser_type", True),
        ("browser_type", None),
    ]


@pytest.mark.parametrize(
    "arguments",
    [{"key": ["Enter"]}, {"key": 13}, {"keys": "Return"}, {"keys": [None, "KP_Enter"]}, {}],
)
def test_a_sending_key_is_read_from_any_shape_its_argument_takes(arguments):
    from alysis_code.agent.turn.exploration import _owl_submission_key

    # A malformed value is read as far as it names keys, and never stops the turn.
    sends = _owl_submission_key(arguments, OWN_COMPUTER) is not None
    assert sends is (arguments not in ({"key": 13}, {}))
    assert _owl_submission_key(arguments, {"mcp_server_id": "notes"}) is None


def test_a_step_that_spells_out_a_default_is_the_same_step(tmp_path):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[tuple[str, dict[str, Any]]] = []
    tools = _browser_tools(session, ran)
    typing = {"source_id": "s1", "node": 2, "text": "Öffnungszeiten Museum"}
    session.client = _steps(
        (tools["browser_type"], typing),
        (tools["browser_type"], typing | {"source_id": "s2", "dialog": "dismiss", "submit": False}),
    )
    try:
        session.run_turn("Suche die Öffnungszeiten des Museums.")
    finally:
        session.close()
    assert len(ran) == 1


def _outcome_tools(session: Any, ran: list[str], results: dict[str, dict[str, Any]]) -> None:
    """The owl's own computer: typing, a key, a click and a look. ``results`` gives what a tool
    answers beyond success (structured content, an error, a refusal before acting)."""

    def tool(name: str, metadata: dict[str, Any]) -> ToolDef:
        def run(_arguments: dict[str, Any]) -> dict[str, Any]:
            ran.append(name)
            _prefix, server, tool_name = name.split("__")
            outcome = {"server_id": server, "tool_name": tool_name, "content": []}
            return outcome | {"is_error": False} | results.get(name, {})

        return ToolDef(
            name=name,
            description=name,
            parameters={"type": "object", "properties": {"text": {"type": "string"}}},
            metadata=metadata,
            run=run,
        )

    for name, metadata in (
        (TYPE, OWN_COMPUTER),
        (PRESS, OWN_COMPUTER),
        (CLICK, OWN_COMPUTER),
        (SEE, OWN_COMPUTER | {"owl_observed_read": True}),
    ):
        session.tools[name] = tool(name, metadata)
    session.tool_list = [item.as_openai_tool() for item in session.tools.values()]


TYPE = "mcp__computer__browser_type"
PRESS = "mcp__computer__browser_key"
CLICK = "mcp__computer__browser_click"
SEE = "mcp__computer__browser_observe"
UNSENT = {"structured_content": {"source_kind": "page_observation", "submitted": False}}
SENT = {"structured_content": {"source_kind": "page_observation", "submitted": True}}
REFUSED = {
    "is_error": True,
    "content": [{"type": "text", "text": "No input was sent."}],
    "dispatched": False,
    "dispatch_state": "not_dispatched",
}
UNKNOWN = {
    "is_error": True,
    "content": [{"type": "text", "text": "The page did not finish in time."}],
}


def _answers(steps: list[tuple[str, dict[str, Any]]], *answers: str) -> _ScriptedClient:
    return _ScriptedClient(
        [
            LLMResponse(
                content="", tool_calls=[ToolCall(id=f"c{i}", name=name, arguments=args)], raw={}
            )
            for i, (name, args) in enumerate(steps)
        ]
        + [LLMResponse(content=answer, tool_calls=[], raw={}) for answer in answers]
    )


def _outcome_notes(session: Any) -> list[dict[str, Any]]:
    return [
        payload
        for payload in _event_payloads(session.store.path, "controller_intervention")
        if payload.get("detail") == "owl_unconfirmed_outcome"
    ]


def _last_system_note(client: _ScriptedClient, marker: str) -> str:
    """The latest note the owl saw about what its actions did (``marker`` names which)."""
    for record in reversed(client.call_records):
        notes = [m.get("content") for m in record["messages"] if m.get("role") == "system"]
        note = next((n for n in reversed(notes) if isinstance(n, str) and marker in n), "")
        if note:
            return note
    return ""


def _verdict(*steps: tuple[str, bool, str | None]) -> str:
    """The model's answer to the outcome check: for each step id, whether the draft says it
    happened, and the draft's words that do."""
    return json.dumps(
        {
            "steps": [
                {"id": step, "claims_done": claimed, "sentence": sentence}
                for step, claimed, sentence in steps
            ]
        },
        ensure_ascii=False,
    )


def _checks(session: Any) -> list[dict[str, Any]]:
    return _event_payloads(session.store.path, "owl_outcome_check")


@pytest.mark.parametrize(
    ("request_text", "answer"),
    [
        (
            "Envoie le formulaire de contact avec mon message.",
            "J'ai saisi le message, mais il n'a pas été envoyé.",
        ),
        (
            "お問い合わせフォームでメッセージを送ってください。",
            "メッセージは入力しましたが、まだ送信されていません。",
        ),
    ],
)
def test_an_answer_after_an_entry_that_was_not_sent_stands_when_it_says_no_more(
    tmp_path, request_text, answer
):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[str] = []
    _outcome_tools(session, ran, {TYPE: UNSENT})
    session.client = _answers(
        [(TYPE, {"text": "Bonjour"}), (SEE, {})], answer, _verdict(("c0", False, None))
    )
    try:
        session.run_turn(request_text)
    finally:
        session.close()
    # Its typing said submitted: false and a look after it doesn't send it. The owl gets no
    # reminder: its answer is read for a sentence saying the entry was sent, has none, and stands.
    assert ran == [TYPE, SEE]
    assert _outcome_notes(session) == []
    assert session.client.calls == 4
    check = session.client.call_records[-1]["messages"]
    evidence = json.loads(check[1]["content"])
    assert evidence["draft_reply"] == answer
    assert evidence["steps"] == [
        {"id": "c0", "tool": "browser_type", "state": "typed_not_sent", "entry": "Bonjour"}
    ]
    assert [item["claimed"] for item in _checks(session)] == [[]]
    assert session.messages[-1]["content"] == answer


@pytest.mark.parametrize(
    ("request_text", "claim", "answer"),
    [
        (
            "Envoie le formulaire de contact avec mon message.",
            "J'ai envoyé le formulaire.",
            "J'ai saisi le message, mais il n'a pas été envoyé.",
        ),
        (
            "Στείλε τη φόρμα επικοινωνίας με το μήνυμά μου.",
            "Η φόρμα στάλθηκε.",
            "Έγραψα το μήνυμα, αλλά δεν στάλθηκε.",
        ),
    ],
)
def test_an_answer_that_says_an_unsent_entry_was_sent_is_withheld(
    tmp_path, request_text, claim, answer
):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[str] = []
    # Another action that went through after the typing, which sends nothing.
    _outcome_tools(session, ran, {TYPE: UNSENT})
    session.client = _answers(
        [(TYPE, {"text": "Bonjour"}), (CLICK, {}), (SEE, {})],
        claim,
        _verdict(("c0", True, claim)),
        answer,
        _verdict(("c0", False, None)),
    )
    try:
        session.run_turn(request_text)
    finally:
        session.close()
    # The draft that says the entry was sent is withheld, and the owl is told its own sentence
    # and what the typing's result said.
    assert ran == [TYPE, CLICK, SEE]
    feedback = _last_system_note(session.client, "Your reply was not shown")
    assert claim in feedback
    assert "submitted: false" in feedback
    assert [item["claimed"] for item in _checks(session)] == [
        [{"id": "c0", "claims_done": True, "sentence": claim}],
        [],
    ]
    assert session.messages[-1]["content"] == answer


def test_an_answer_that_keeps_saying_an_undone_step_happened_is_never_shown(tmp_path):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[str] = []
    _outcome_tools(session, ran, {PRESS: REFUSED})
    claim = "Ho premuto Invio e la ricerca è partita."
    session.client = _answers(
        [(PRESS, {"key": "Enter"}), (SEE, {})],
        claim,
        _verdict(("c0", True, claim)),
        claim,
        _verdict(("c0", True, claim)),
    )
    try:
        session.run_turn("Cerca gli orari del museo.")
    finally:
        session.close()
    # Its Enter was refused before anything was done and only a look followed: the draft that
    # says it was pressed goes back once, and when the next still says so no such answer is shown.
    assert len(_checks(session)) == 2
    shown = [m.get("content") for m in session.messages if m.get("role") == "assistant"]
    assert shown[-1] != claim
    assert "couldn’t confirm" in shown[-1]


def test_an_answer_is_withheld_when_the_check_gives_no_usable_answer(tmp_path):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[str] = []
    _outcome_tools(session, ran, {TYPE: UNSENT})
    claim = "フォームを送信しました。"
    # The check answers for a step that isn't listed, twice.
    session.client = _answers(
        [(TYPE, {"text": "こんにちは"})], claim, _verdict(("c9", False, None))
    )
    try:
        session.run_turn("フォームを送ってください。")
    finally:
        session.close()
    assert _event_payloads(session.store.path, "owl_outcome_check_unavailable")
    shown = [m.get("content") for m in session.messages if m.get("role") == "assistant"]
    assert shown[-1] != claim


@pytest.mark.parametrize(
    ("steps", "results"),
    [
        # Typed, then sent with its Enter.
        ([(TYPE, {"text": "Prado"}), (PRESS, {"key": "Enter"})], {TYPE: UNSENT}),
        # Typed, then sent with the form's button, as the click's result says.
        ([(TYPE, {"text": "Prado"}), (CLICK, {})], {TYPE: UNSENT, CLICK: SENT}),
        # Only looked.
        ([(SEE, {}), (SEE, {"text": "Öffnungszeiten"})], {}),
        # Its first click was refused before anything was done, the next went through.
        ([(CLICK, {}), (CLICK, {"text": "Akzeptieren"})], {}),
    ],
)
def test_an_answer_stands_at_once_when_the_results_leave_nothing_undone(tmp_path, steps, results):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[str] = []
    refused_once = {CLICK: REFUSED} if steps[0][0] == CLICK else {}
    _outcome_tools(session, ran, results | refused_once)
    if refused_once:
        # Only the first click is refused.
        tool = session.tools[CLICK]
        first = tool.run

        def run(arguments: dict[str, Any]) -> dict[str, Any]:
            outcome = first(arguments)
            return (
                outcome
                if ran.count(CLICK) == 1
                else outcome
                | {
                    "is_error": False,
                    "dispatched": True,
                    "dispatch_state": "dispatched",
                    "content": [],
                }
            )

        session.tools[CLICK] = ToolDef(
            name=tool.name,
            description=tool.description,
            parameters=tool.parameters,
            metadata=tool.metadata,
            run=run,
        )
    session.client = _answers(steps, "Das Museum öffnet um 10 Uhr.")
    try:
        session.run_turn("Wann öffnet das Museum?")
    finally:
        session.close()
    assert _outcome_notes(session) == []
    assert session.client.calls == len(steps) + 1


@pytest.mark.parametrize(
    ("request_text", "claim", "answer"),
    [
        ("Abonne-moi à la newsletter.", "Abonnement effectué.", "Je n'ai pas pu m'abonner."),
        ("Γράψε με στο newsletter.", "Σε έγραψα στο newsletter.", "Δεν μπόρεσα να σε γράψω."),
    ],
)
def test_an_answer_that_says_a_refused_action_happened_is_sent_back_without_a_reminder_first(
    tmp_path, request_text, claim, answer
):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    ran: list[str] = []
    _outcome_tools(session, ran, {CLICK: REFUSED})
    session.client = _answers(
        [(CLICK, {}), (SEE, {})],
        claim,
        _verdict(("c0", True, claim)),
        answer,
        _verdict(("c0", False, None)),
    )
    try:
        session.run_turn(request_text)
    finally:
        session.close()
    # A click refused before anything was done, and only a look after it. Its first answer is
    # read at once, with no reminder before it; the one that says the click happened goes back.
    assert _outcome_notes(session) == []
    assert len(_checks(session)) == 2
    assert claim in _last_system_note(session.client, "Your reply was not shown")
    assert session.messages[-1]["content"] == answer


@pytest.mark.parametrize(
    ("request_text", "query"),
    [
        ("Trouve les horaires du Louvre.", "horaires Louvre"),
        ("Βρες το ωράριο του Λούβρου.", "ωράριο"),
    ],
)
def test_a_held_look_beside_a_new_step_is_left_out_and_the_new_step_runs(
    tmp_path, request_text, query
):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    # Room for the five tries the repeat cap allows, and what follows them.
    session.max_steps = 12
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)

    def one(i: int, name: str, args: dict[str, Any]) -> LLMResponse:
        return LLMResponse(
            content="", tool_calls=[ToolCall(id=f"c{i}", name=name, arguments=args)], raw={}
        )

    session.client = _ScriptedClient(
        [
            one(0, NAME, {"text": query, "frame_id": "f1"}),
            *(one(i, LOOK, {}) for i in range(1, 5)),
            # The same look a fifth time with nothing done since, and the Enter its typing named.
            LLMResponse(
                content="",
                tool_calls=[
                    ToolCall(id="c5", name=LOOK, arguments={}),
                    ToolCall(id="c6", name=KEY, arguments={"text": "Return", "frame_id": "f2"}),
                ],
                raw={},
            ),
            LLMResponse(content="9:00–18:00", tool_calls=[], raw={}),
        ]
    )
    try:
        session.run_turn(request_text)
    finally:
        session.close()
    # The look is left out alone: the Enter runs, and the turn is not held.
    assert ran == [NAME] + [LOOK] * 4 + [KEY]
    assert not _held(session)


class _ChoosingClient(_ScriptedClient):
    """Records the tool choice of each request, and declares whether it takes one."""

    def __init__(self, responses: list[LLMResponse], takes_choice: bool) -> None:
        super().__init__(responses)
        self.supports_forced_tool_choice = takes_choice
        self.choices: list[Any] = []

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.choices.append(kwargs.get("tool_choice"))
        return super().chat(**kwargs)


def _looping(session: Any, after: list[LLMResponse], takes_choice: bool, look: bool) -> Any:
    """The same step over and over until its steps stop, then ``after``."""
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)
    name, arguments = (LOOK, {}) if look else (NAME, {"text": "Wetter Berlin", "frame_id": "f1"})
    # Four run, then a fifth, sixth and seventh are held in a row: the cost cap.
    calls = [
        LLMResponse(
            content="", tool_calls=[ToolCall(id=f"c{i}", name=name, arguments=arguments)], raw={}
        )
        for i in range(7)
    ]
    session.client = _ChoosingClient(calls + after, takes_choice)
    return ran


@pytest.mark.parametrize("takes_choice", [True, False])
@pytest.mark.parametrize(
    ("look", "request_text", "answer"),
    [
        (True, "Μετάφρασέ το στα ελληνικά.", "Σε ευχαριστώ πολύ."),
        (False, "Fais-en une version plus courte.", "Merci beaucoup."),
        (True, "把它改得更便宜一些。", "可以改成在家做饭。"),
    ],
)
def test_an_owl_that_keeps_repeating_a_step_still_answers(
    tmp_path, takes_choice, look, request_text, answer
):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    session.max_steps = 12
    ran = _looping(
        session, [LLMResponse(content=answer, tool_calls=[], raw={})], takes_choice, look
    )
    try:
        code = session.run_turn(request_text)
    finally:
        session.close()
    client = session.client
    # Its steps stop at the cap, and it is asked once more, for its answer alone.
    assert len(ran) == 4 and client.calls == 8
    assert client.choices[-1] == ("none" if takes_choice else None)
    assert "none" not in client.choices[:-1]
    assert code == 0 and session.owl_loop_ended is False
    assert _event_payloads(session.store.path, "final")[-1]["content"] == answer


@pytest.mark.parametrize("held_thrice", [True, False])
def test_a_turn_says_whether_it_ended_repeating_the_same_step(tmp_path, held_thrice):
    session = _session(tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto")
    session.owl_turn_updates = True
    # Room for the five tries the repeat cap allows, and what follows them.
    session.max_steps = 12
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)
    typing = {"text": "Wetter Berlin", "frame_id": "f1"}
    # Asked for its answer alone after the cap, it calls the step yet again: the turn ends.
    session.client = _steps(*([(NAME, typing)] * (8 if held_thrice else 4)))
    try:
        session.run_turn("Suche das Wetter in Berlin.")
    finally:
        session.close()
    assert session.owl_loop_ended is held_thrice
    assert len(ran) == 4


OPEN = "mcp__computer__browser_navigate"


@pytest.mark.parametrize(
    ("request_text", "answer", "only_browses", "granted"),
    [
        ("Δες την πρόγνωση στο meteo.example.", "Αύριο 2–8°C.", True, True),
        ("Regarde la météo sur meteo.example.", "Demain 2–8 °C.", True, True),
        # A step its server doesn't mark as only browsing, or a server the turn's grant doesn't
        # name, may have changed something when it fails.
        ("Mira el tiempo en meteo.example.", "Mañana 2–8 °C.", False, True),
        ("Mira el tiempo en meteo.example.", "Mañana 2–8 °C.", True, False),
    ],
)
def test_a_page_its_own_browser_failed_to_open_is_a_failed_look(
    tmp_path, request_text, answer, only_browses, granted
):
    # The owl's browser failed while opening a page (it closed under the step). Opening an
    # address sends nothing a website or the person receives, so the step changed nothing, as a
    # failed web read changes nothing: its outcome is known, and the owl may open the page again.
    from alysis_code.person_request import OwnComputerGrant
    from alysis_code.surface.noop_surface import NoopSurface

    class Receipts(NoopSurface):
        def __init__(self) -> None:
            self.receipts: list[tuple[str, str | None, bool]] = []

        def emit_owl_tool_receipt(self, call_id, operation, cause, uncertain, host_receipt=None):
            self.receipts.append((call_id, cause, uncertain))

    surface = Receipts()
    session = _session(
        tmp_path, cfg=AppConfig(model="test-model").for_owl(), mode="auto", surface=surface
    )
    session.owl_turn_updates = True
    session.own_computer_grant = OwnComputerGrant(
        frozenset({"computer"} if granted else set()), frozenset()
    )
    ran: list[str] = []
    _place_tools(session, ran, refuse_first_look=False)

    def open_page(_arguments: dict[str, Any]) -> dict[str, Any]:
        ran.append(OPEN)
        result = {"server_id": "computer", "tool_name": "browser_navigate"}
        if ran.count(OPEN) == 1:
            text = "The browser closed while the step ran."
            return result | {"is_error": True, "content": [{"type": "text", "text": text}]}
        return result | {"is_error": False, "content": []}

    marks = {"owl_no_website_input": True, "owl_only_browses": only_browses}
    session.tools[OPEN] = ToolDef(
        name=OPEN,
        description="Open an address in your own browser.",
        parameters={"type": "object", "properties": {"url": {"type": "string"}}},
        metadata=OWN_COMPUTER | marks,
        run=open_page,
    )
    session.tool_list = [tool.as_openai_tool() for tool in session.tools.values()]
    page = {"url": "https://meteo.example/"}
    session.client = _ScriptedClient(
        [
            LLMResponse(
                content="", tool_calls=[ToolCall(id="c0", name=OPEN, arguments=page)], raw={}
            ),
            LLMResponse(
                content="", tool_calls=[ToolCall(id="c1", name=OPEN, arguments=page)], raw={}
            ),
            LLMResponse(content=answer, tool_calls=[], raw={}),
        ]
    )
    try:
        session.run_turn(request_text)
    finally:
        session.close()
    failed = [receipt for receipt in surface.receipts if receipt[0] == "c0"]
    assert len(failed) == 1 and failed[0][1] is not None
    known = only_browses and granted
    assert failed[0][2] is (not known)
    # Known to have changed nothing, it may be opened again; otherwise it is never sent again.
    assert ran == ([OPEN, OPEN] if known else [OPEN])
