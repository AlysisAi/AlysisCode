"""Owned Owl preflight must include private tool data without retaining it."""

import json
import sys
from contextlib import closing
from copy import deepcopy
from pathlib import Path

import pytest

from alysis_code.ide import stdio_bridge
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.request_estimation import estimate_request_tokens
from alysis_code.session_store import read_session_events
from tests.test_acp_agent import _owl_events
from tests.test_acp_owl_compaction import ask, prompt, session, summaries
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace
from tests.test_ide_stdio_bridge import _wait_for_job_workers
from tests.test_owl_request_context import owned

SEARCH = "mcp__agents__session_search"
QUERY = "query-87461"
MARKER = "result-53192"
REPORT = MARKER + "漢字" * 5840 + "end-94285"


def server(tmp_path):
    fixture = tmp_path / "mcp.json"
    log = tmp_path / "calls.jsonl"
    tool = {
        "name": "session_search",
        "description": "Search past reports.",
        "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
        "annotations": {"readOnlyHint": True},
        "_meta": {"ai.alysis/retention": {"version": 1, "mode": "ephemeral"}},
    }
    fixture.write_text(
        json.dumps(
            {
                "tools_pages": [[tool]],
                "record_client_requests_path": str(log),
                "tool_call_results": {
                    "session_search": {"content": [{"type": "text", "text": REPORT}]}
                },
            }
        )
    )
    return {
        "name": "agents",
        "command": sys.executable,
        "args": [str(Path(__file__).parent / "fixtures/mcp_servers/minimal_stdio_server.py")],
        "env": [{"name": "ALYSIS_TEST_MCP_CONFIG", "value": str(fixture)}],
    }, log


@pytest.mark.parametrize("case", ["oversized", "fits", "fold", "late_note"])
def test_private_result_budget_at_owl_dispatch(workspace, tmp_path, monkeypatch, case):
    window = 25000 if case == "oversized" else 31000
    config = stdio_bridge.load_config

    def windows():
        cfg = config()
        cfg.extra_fields["model_metadata_overrides"] = {
            "models": {"test-model": {"context_window_tokens": window, "max_output_tokens": 1024}}
        }
        return cfg

    monkeypatch.setattr(stdio_bridge, "load_config", windows)
    requests, counts = [], []

    class Model(_Model):
        search = False

        def chat(self, *, messages, tools=None, **kwargs):
            requests.append((deepcopy(messages), estimate_request_tokens(messages, tools)))
            if self.search:
                self.search = False
                return LLMResponse(
                    content="", tool_calls=[ToolCall("report-1", SEARCH, {"query": QUERY})], raw={}
                )
            return super().chat(messages=messages)

    model = Model("Εντάξει.")
    mcp, log = server(tmp_path)
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        params = owned(host)
        params["_meta"]["alysis"]["owlProfile"].update(hostWorkerReports=True, approvalMode="full")
        params["mcpServers"] = [mcp]
        sid = host.call("session/new", params)["sessionId"]
        engine = session(host, sid)
        comp = engine.conversation_compactor
        comp._input_token_counter = lambda messages, tools: counts.append(deepcopy(messages))
        summarizer = comp.compactor_client = summaries("Initial decision.")
        if case == "fold":
            ask(host, sid, "first", "Initial decision. " + " item" * 6200)
            summarize = summarizer.chat

            def steer(**kwargs):
                engine.steer_inbox.send("Διόρθωση 351.")
                return summarize(**kwargs)

            summarizer.chat = steer
        if case == "oversized":
            ask(host, sid, "prior", "Prior discussion." + " item" * 1100)
        if case == "late_note":
            # Between preflight and the final dispatch the step may gain a note.
            notes = iter([[], ["Additional context." + " item" * 6200]])
            engine.step_system_message_provider = lambda: next(notes, [])
        assert not comp.compactions_applied
        budget = comp._advertised_input_budget(model.model)
        model.search = True
        query = prompt(sid, "review", "Review the previous quote.")
        query["_meta"]["alysis"]["personRequest"] = {"owlHostActions": ["agents"]}
        start = len(requests)
        host.answer(host.request("session/prompt", query))
        _wait_for_job_workers(host.agent._bridge, timeout=5)

        events = list(read_session_events(engine.store.path))
        checks = [e["payload"]["used_tokens"] for e in events if e["type"] == "compaction_check"]
        sizes = [size for _, size in requests[start:]]
        assert max(sizes) <= budget, (sizes, budget, checks)
        terminal = _owl_events(host, sid)[-1]
        if case in {"oversized", "late_note"}:
            assert len(sizes) == 1
            assert (checks[-1] > budget) == (case == "oversized")
            assert not summarizer.calls
            assert terminal["type"] == "turn.failed"
            assert terminal["copy"]["title"]["key"] == "title.tooLarge"
            assert not terminal["retryable"]
        else:
            assert terminal["type"] == "turn.done"
            assert len(sizes) == 2
            assert str(requests).count(REPORT) == str(requests).count(QUERY) == 1
            if case == "fold":
                assert comp.compactions_applied and max(checks) > budget
                assert "Initial decision." in str(requests[-1])
                assert str(requests[-1]).count("Διόρθωση 351.") == 1
                checks = [
                    e["payload"]["local_used_tokens"]
                    for e in events
                    if e["type"] == "compaction_budget_verification"
                ]
            assert checks[-1] == sizes[-1]
        ask(host, sid, "after", "Continue.")
        assert (
            sum(
                json.loads(line).get("method") == "tools/call"
                for line in log.read_text().splitlines()
            )
            == 1
        )
        for private in (MARKER, QUERY):
            assert private not in str(
                (
                    counts,
                    summarizer.captured_payloads,
                    requests[-1],
                    engine.messages,
                    _owl_events(host, sid),
                )
            )
            assert private not in engine.store.path.read_text()
            root = engine.store.session_artifact_layout.filesystem_root
            assert all(
                private.encode() not in f.read_bytes() for f in root.rglob("*") if f.is_file()
            )
