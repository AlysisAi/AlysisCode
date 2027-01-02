"""What a found tool makes a long chat pay for again, by OpenAI's rules for its prompt cache."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from contextlib import closing
from pathlib import Path
from typing import Any

import httpx
import pytest

from alysis_code.agent.tool_discovery import JOINED_TOOLS_MAX
from alysis_code.compaction.conversation_compactor import MEMORY_MARKER
from alysis_code.llm import openai_responses
from alysis_code.llm.metadata import JOINED_TOOLS_KEY
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_owl_reload import send, setup
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine
from tests.test_acp_session_load import workspace as workspace
from tests.test_ide_stdio_bridge import _wait_for_job_workers

MCP_SERVER = Path(__file__).parent / "fixtures" / "mcp_servers" / "minimal_stdio_server.py"


class PromptCache:
    """OpenAI's prompt cache for GPT-5.6 and later (developers.openai.com, prompt caching).

    A request is kept up to its latest message of the user or tool result, and up to the end of its
    opening instructions. It reads the longest kept prompt that ends there or at one of its earlier
    20 such messages. The tools are the start of the prompt.
    """

    def __init__(self) -> None:
        self.kept: set[str] = set()

    def request(self, payload: dict[str, Any]) -> tuple[int, int, int]:
        """(read, written, whole) in tokens of about four bytes."""
        digest, size, prefix, sizes, ends = hashlib.sha256(), 0, [], [], []
        items = payload["input"]
        opening = next(
            (n for n, item in enumerate(items) if item.get("role") not in {"system", "developer"}),
            len(items),
        )
        for number, unit in enumerate([payload.get("tools") or [], *items], start=-1):
            text = json.dumps(unit, ensure_ascii=False, sort_keys=True)
            digest.update(text.encode())
            size += len(text.encode()) // 4
            prefix.append(digest.hexdigest())
            sizes.append(size)
            if number < 0:
                continue
            after = items[number + 1] if number + 1 < len(items) else {}
            output = unit.get("type") == "function_call_output"
            if (
                unit.get("role") == "user"
                or (output and after.get("type") != "function_call_output")
                or number == opening - 1
            ):
                ends.append(len(prefix) - 1)
        read = max(
            (sizes[at] for at in {*ends[-21:], *ends[:1]} if prefix[at] in self.kept), default=0
        )
        writes = [at for at in {*ends[-1:], *ends[:1]} if sizes[at] >= 1024]
        self.kept.update(prefix[at] for at in writes)
        return read, max(0, max((sizes[at] for at in writes), default=0) - read), size


class Provider:
    """The Responses endpoint: answers with the next line of the script and keeps the prompts."""

    def __init__(self, script: list[Any], refuse: str = "") -> None:
        self.script = list(script)
        self.cache = PromptCache()
        self.refuse = refuse
        self.refused = 0
        self.aside: dict[str, Any] = {"claims_result": False}
        self.requests: list[dict[str, Any]] = []
        self.usage: list[tuple[int, int, int]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        if request.url.path.endswith("/input_tokens"):
            return httpx.Response(404, json={})
        _check(payload)
        if self.refuse and "additional_tools" in json.dumps(payload):
            self.refused += 1
            return httpx.Response(400, json={"error": {"message": self.refuse}})
        n = len(self.requests)
        if payload.get("tools"):
            self.requests.append(payload)
            self.usage.append(self.cache.request(payload))
            step = self.script.pop(0) if self.script else "ok"
        else:  # A question of the engine's own, about the reply or for a summary.
            step = json.dumps(self.aside)
        calls = step if isinstance(step, list) else []
        output: list[dict[str, Any]] = [
            {
                "type": "function_call",
                "id": f"fc_{n}_{i}",
                "call_id": f"call_{n}_{i}",
                "name": name,
                "arguments": json.dumps(arguments),
                "status": "completed",
            }
            for i, (name, arguments) in enumerate(calls)
        ]
        if not calls:
            content = [{"type": "output_text", "text": step, "annotations": []}]
            output = [
                {"type": "message", "id": f"msg_{n}", "role": "assistant", "content": content}
            ]
        body = {"id": f"resp_{n}", "model": "m", "status": "completed", "output": output}
        return httpx.Response(200, json=body)


def _check(payload: dict[str, Any]) -> None:
    """What the API refuses."""
    names = [tool["name"] for tool in payload.get("tools") or []]
    for item in payload["input"]:
        if item.get("type") == "additional_tools":
            assert item["role"] == "developer" and item["tools"]
            names += [tool["name"] for tool in item["tools"]]
        assert not any(key.startswith("_") for key in item), item.keys()
    assert len(names) == len(set(names)) <= 128


def client(provider: Provider, model: str = "test-model", parts: bool = True, key: str = "alysis"):
    return OpenAIResponsesClient(
        base_url="https://provider.invalid/v1",
        api_key="test-key",
        model=model,
        provider_key=key,
        transport=httpx.MockTransport(provider),
        supports_prompt_parts=parts,
    )


def say(host: _Engine, sid: str, turn: str, text: str, *notes: str, **meta: Any) -> None:
    """One line of the person with what the owls' server adds for it: the time, which stays in the
    chat, and what it recalled for this line only. Every card is allowed once."""
    params = _owl_prompt(sid, turn, text)
    params["_meta"]["alysis"].update(meta, keptContext=True)
    params["prompt"][:0] = [
        {"type": "text", "text": note, "annotations": {"audience": ["assistant"]}} for note in notes
    ]
    if notes:
        params["prompt"][0]["_meta"] = {"alysis": {"keep": True, "owlMoment": True}}
    request, allowed = host.request("session/prompt", params), set()
    while True:
        message = host.out.wait_for(
            lambda m: (
                (m.get("id") == request and "method" not in m)
                or (m.get("method") == "session/request_permission" and m["id"] not in allowed)
            )
        )
        if "method" not in message:
            assert "error" not in message, message
            break
        allowed.add(message["id"])
        options = message["params"]["options"]
        chosen = next(o["optionId"] for o in options if o["kind"] == "allow_once")
        outcome = {"outcome": {"outcome": "selected", "optionId": chosen}}
        send(host, {"id": message["id"], "result": outcome})
    _wait_for_job_workers(host.agent._bridge, timeout=5)


@pytest.fixture(autouse=True)
def _no_refusals():
    openai_responses._RESPONSES_REFUSED_JOINED_TOOLS.clear()
    yield
    openai_responses._RESPONSES_REFUSED_JOINED_TOOLS.clear()


@pytest.fixture
def notes_server(tmp_path: Path) -> dict[str, Any]:
    """A server the host mounts whose tools are more than go up front."""
    page = [
        {
            "name": f"note_{n}",
            "description": f"Reads notebook number {n}. " + "Σημειωματάριο. " * 20,
            "inputSchema": {"type": "object", "properties": {}, "required": []},
            "annotations": {"readOnlyHint": True},
        }
        for n in range(80)
    ]
    config = tmp_path / "notes.json"
    config.write_text(json.dumps({"tools_pages": [page]}), encoding="utf-8")
    return {
        "name": "notebooks",
        "command": sys.executable,
        "args": [os.fspath(MCP_SERVER)],
        "env": [{"name": "ALYSIS_TEST_MCP_CONFIG", "value": os.fspath(config)}],
    }


def owned(host: _Engine, *servers: dict[str, Any]) -> dict[str, Any]:
    params = setup(host)
    info = params["_meta"]["alysis"]
    info.update(localCommands=False, managedBrowser=False)
    info["owlProfile"].update(generalAssistant=True, chiefOfStaff=True)
    params["mcpServers"] = list(servers)
    return params


LONG = "Το ταξίδι στην Αθήνα έχει πολλές στάσεις. " * 200
LINES = [
    "Τι ώρα είναι;",
    "Et demain ?",
    "Βρες τις σημειώσεις μου",
    "谢谢",
    "And the other ones?",
    "Ναι",
]


def work(*names: str) -> list[Any]:
    """Six lines: two long answers, a tool found and used, a short one, another tool found."""
    return [
        LONG,
        LONG,
        [("tool_search", {"names": [f"mcp__notebooks__{names[0]}"]})],
        [(f"mcp__notebooks__{names[0]}", {})],
        "βρέθηκε",
        "de rien",
        [("tool_search", {"names": [f"mcp__notebooks__{names[1]}"]})],
        "fertig",
        "τέλος",
    ]


def talk(workspace: Path, monkeypatch: Any, engine_client: Any, *servers: dict[str, Any]) -> None:
    """The chat's lines, each with a note of its own from the host, as the owls' server adds."""
    with closing(_Engine(workspace, monkeypatch, engine_client)) as host:
        sid = host.call("session/new", owned(host, *servers))["sessionId"]
        for n, line in enumerate(LINES):
            say(host, sid, f"t{n}", line, f"Ώρα του υπολογιστή: 10:0{n}", f"Recalled: {n}")


def names_in_front(payload: dict[str, Any]) -> list[str]:
    return [tool["name"] for tool in payload["tools"]]


def joined(payload: dict[str, Any]) -> list[tuple[str, list[str]]]:
    """The tools that joined, each with the call whose result they stand after."""
    items = payload["input"]
    return [
        (items[at - 1]["call_id"], [tool["name"] for tool in item["tools"]])
        for at, item in enumerate(items)
        if item.get("type") == "additional_tools"
    ]


@pytest.mark.parametrize(
    ("key", "model"), [("alysis", "gpt-6-luna"), ("openai-responses", "gpt-6.1-terra")]
)
def test_a_found_tool_doesnt_pay_for_the_whole_chat_again(
    workspace, monkeypatch, notes_server, key, model
):
    provider = Provider(work("note_70", "note_71"))
    talk(workspace, monkeypatch, client(provider, model, key=key), notes_server)
    requests = provider.requests

    # From the third line on the chat is long: what a request writes again stays a small part of it.
    assert len(requests) == 9
    for _read, written, whole in provider.usage[3:]:
        assert written * 4 < whole, provider.usage

    # The list in front never changes; each found tool stands right after the search that found it,
    # and stays there in every later line.
    assert all(names_in_front(p) == names_in_front(requests[0]) for p in requests)
    first = ("call_2_0", ["mcp__notebooks__note_70"])
    second = ("call_6_0", ["mcp__notebooks__note_71"])
    assert [joined(p) for p in requests] == [[]] * 3 + [[first]] * 4 + [[first, second]] * 2


@pytest.mark.parametrize("words", ["Unknown item: additional_tools", "Unsupported input item."])
def test_a_provider_that_refuses_joined_tools_gets_them_in_front(
    workspace, monkeypatch, notes_server, words
):
    provider = Provider(work("note_70", "note_71"), refuse=words)
    talk(workspace, monkeypatch, client(provider), notes_server)
    # Asked once in the whole chat, and every line is answered.
    assert provider.refused == 1 and len(provider.requests) == 9
    assert "mcp__notebooks__note_70" in names_in_front(provider.requests[3])


def test_many_found_tools_stay_within_the_providers_limit(workspace, monkeypatch, notes_server):
    # Each found tool stays where it joined, until the request would carry too many.
    searches = [
        [("tool_search", {"limit": 15, "names": [f"mcp__notebooks__note_{n}" for n in found]})]
        for found in (range(at, at + 15) for at in (5, 20, 35, 50, 65))
    ]
    provider = Provider([step for search in searches for step in (search, "ok")])
    talk(workspace, monkeypatch, client(provider), notes_server)
    held = [sum(len(tools) for _at, tools in joined(p)) for p in provider.requests]
    assert 15 < max(held) <= JOINED_TOOLS_MAX
    assert all(names_in_front(p) == names_in_front(provider.requests[0]) for p in provider.requests)
    # What the newest search found is there.
    assert "mcp__notebooks__note_79" in joined(provider.requests[9])[-1][1]


def test_what_is_saved_of_a_shortened_chat_has_no_notes(
    workspace, monkeypatch, notes_server, tmp_path
):
    # An engine from before them opens the same file, and passes on to a provider what it finds there.
    provider = Provider(["ok"] * 8 + work("note_70", "note_71"))
    with closing(_Engine(workspace, monkeypatch, client(provider))) as host:
        sid = host.call("session/new", owned(host, notes_server))["sessionId"]
        for n, line in enumerate([*[LONG] * 8, *LINES]):
            say(host, sid, f"t{n}", line, f"Ώρα του υπολογιστή: 10:{n:02}")
        engine = host.agent._bridge._sessions[sid].agent_session
        lists = ("constraints", "decisions", "work_done", "open_threads", "next_steps")
        provider.aside = {"goal": "Ταξίδι", **{name: [] for name in lists}}
        provider.script = [json.dumps(provider.aside)]
        engine.messages, shortened = engine.conversation_compactor.compact_now(
            messages=engine.messages, tool_list=engine.tool_list, main_model="test-model"
        )
        assert shortened and any(JOINED_TOOLS_KEY in m for m in engine.messages)
    files = [f.read_text(encoding="utf-8") for f in (tmp_path / "data").rglob("*.jsonl")]
    assert any(MEMORY_MARKER in saved for saved in files)
    assert not any(JOINED_TOOLS_KEY in saved for saved in files)
