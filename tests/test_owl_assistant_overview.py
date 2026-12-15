"""What reaches the model when the person asks their main owl for an overview."""

from contextlib import closing

import pytest

from alysis_code.agent.tool_definition import ToolDef
from alysis_code.bots.owl_system import OwlProfile, owl_system_prompt
from alysis_code.llm.types import LLMResponse, ToolCall
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace
from tests.test_ide_stdio_bridge import _wait_for_job_workers


@pytest.mark.parametrize("chief", [False, True])
def test_help_is_for_the_default_assistant_regardless_of_name_or_management_role(chief):
    primary = OwlProfile("one", "Cedar", general_assistant=True, chief_of_staff=chief)
    other = OwlProfile("two", "Alysis Owl", chief_of_staff=chief)
    guidance = owl_system_prompt(primary)
    assert "reply directly" in guidance
    assert "two or three short sentences" in guidance
    assert "practical examples" in guidance
    assert "current permissions" in guidance
    assert "app_settings" in guidance and "places" in guidance
    assert "practical examples" not in owl_system_prompt(other)
    assert "list_unread_notifications" not in owl_system_prompt(other)


def test_overview_reads_reach_the_persons_turn(workspace, monkeypatch):
    observations = {
        "list_bots": "Cedar is busy",
        "trigger_info": "Morning report paused",
        "list_unread_notifications": "Budget question awaiting approval",
    }
    calls = []
    requests = []

    def read(name):
        def run(args):
            calls.append((name, args))
            return {
                "server_id": "agents",
                "tool_name": name,
                "is_error": False,
                "content": [{"type": "text", "text": observations[name]}],
            }

        return ToolDef(
            f"mcp__agents__{name}",
            name,
            {"type": "object"},
            run,
            {
                "tool_type": "mcp",
                "mcp_server_id": "agents",
                "host_mcp_tool": name,
                "owl_observed_read": True,
            },
        )

    class Recorder(_Model):
        def chat(self, *, messages, **kwargs):
            requests.append("\n".join(str(m["content"]) for m in messages))
            if len(requests) > len(observations):
                return super().chat(messages=messages, **kwargs)
            name = list(observations)[len(requests) - 1]
            args = {"action": "list"} if name == "trigger_info" else {}
            step = ToolCall(name, f"mcp__agents__{name}", args)
            return LLMResponse(content="", tool_calls=[step], raw={})

    model = Recorder("Cedar travaille. Le rapport est en pause. Le budget attend votre accord.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            owlTurnEvents=True,
            owlProfile={"owlId": "juniper", "name": "Juniper", "generalAssistant": True},
        )
        sid = host.call("session/new", setup)["sessionId"]
        session = host.agent._bridge._sessions[sid].agent_session
        for name in observations:
            session.tools[f"mcp__agents__{name}"] = read(name)
        prompt = _owl_prompt(sid, "overview", "Où en sommes-nous et que dois-je décider ?")
        prompt["_meta"]["alysis"]["personRequest"] = {"owlHostActions": ["agents"]}
        host.call("session/prompt", prompt)
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        assert _owl_events(host, sid)[-1]["type"] == "turn.done"

    assert calls == [
        ("list_bots", {}),
        ("trigger_info", {"action": "list"}),
        ("list_unread_notifications", {}),
    ]
    assert all(text in requests[-1] for text in observations.values())
    assert all(name in requests[0] for name in observations)
    assert "leave notifications unread" in requests[0]
    assert "cannot verify" in requests[0]
