"""Owned Owl prompt costs and availability across actual ACP turns."""

from contextlib import closing
from copy import deepcopy

import pytest

from alysis_code.agent.prompt_context import refresh_session_environment_context_message
from alysis_code.agent.reproduction_first import REPRODUCTION_FIRST_CONDITIONAL_DIRECTIVE
from alysis_code.agent.task_artifact_binding import TOOL_NAME, TOOL_RULES, binding_parameters
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_owl_reload import setup
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace
from tests.test_ide_stdio_bridge import _wait_for_job_workers

pytestmark = pytest.mark.usefixtures("empty_home")


def owned(host):
    params = setup(host)
    info = params["_meta"]["alysis"]
    info.update(localCommands=False, managedBrowser=False, owlId="juniper")
    info["owlProfile"].update(generalAssistant=True, chiefOfStaff=True)
    return params


def test_owl_declaration_details_follow_the_offer_without_changing_tools(workspace, monkeypatch):
    requests = []

    class Recorder(_Model):
        def chat(self, *, messages, tools=None, **kwargs):
            if tools:
                requests.append((deepcopy(tools), deepcopy(messages)))
            return super().chat(messages=messages)

    with closing(_Engine(workspace, monkeypatch, Recorder("Εντάξει."))) as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        for n, text in enumerate(
            (
                "你好！",
                "Make `python3 calc.py` pass.",
                "Γράψε την τελική αναφορά στο reports/final.pdf.",
                "Vielen Dank!",
            )
        ):
            host.call("session/prompt", _owl_prompt(sid, f"request-{n}", text))
            _wait_for_job_workers(host.agent._bridge, timeout=5)

        assert len(requests) == 4
        tools = requests[0][0]
        names = {t["function"]["name"] for t in tools}
        assert {TOOL_NAME, "fs_read", "make_owl_file", "start_owl_worker"} <= names
        assert "shell_run" not in names
        definition = next(t["function"] for t in tools if t["function"]["name"] == TOOL_NAME)
        assert definition["parameters"] == binding_parameters(None)
        assert TOOL_RULES not in definition["description"]
        assert "active_workdir" in definition["description"]
        for (offered, messages), detailed in zip(requests, [0, 1, 1, 0], strict=True):
            assert offered == tools
            guidance = "\n".join(m["content"] for m in messages if m["role"] == "system")
            assert guidance.count(TOOL_RULES) == detailed
            # An action whose card was denied or ran out stops there, but the person may ask again.
            assert "When the user denies or discards an approval" in guidance
            assert "asks for it again in a later message, that is a new request" in guidance
        session = host.agent._bridge._sessions[sid].agent_session
        assert TOOL_RULES not in str(session.messages)


def test_disabled_shell_has_no_command_grant_instructions_on_refresh(workspace, monkeypatch):
    with closing(_Engine(workspace, monkeypatch, _Model("unused"))) as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        session = host.agent._bridge._sessions[sid].agent_session
        for refresh in (False, True):
            if refresh:
                refresh_session_environment_context_message(session)
            (environment,) = [
                m["content"]
                for m in session.messages
                if str(m.get("content")).startswith("<environment_context>")
            ]
            # It has a computer of its own, with a command tool: nothing here may sound as if that
            # was off, or the owl says that it can't open its files.
            assert "if you have a tool that runs commands there, it works" in environment
            assert "disabled" not in environment and "\nshell: " not in environment
            assert "permissions.git_metadata=true" not in environment
            assert "deny_write_prefixes" in environment and ".git" in environment
            assert "credentials" in environment and "denial" in environment


def test_owl_skill_sources_are_shared_only_for_an_identical_complete_list(workspace, monkeypatch):
    from dataclasses import replace

    from alysis_code.skills.prompting import build_skill_advertise_block

    with closing(_Engine(workspace, monkeypatch, _Model("unused"))) as host:
        sid = host.call("session/new", owned(host))["sessionId"]
        session = host.agent._bridge._sessions[sid].agent_session
        skills = session.skills_ordered
        (block,) = [
            m["content"]
            for m in session.messages
            if str(m.get("content")).startswith("<skill_context>")
        ]
        assert len(skills) > 1
        assert all(f"- {skill.name} | " in block for skill in skills)
        assert block.count("trust=untrusted") == 1
        assert block.count("source=bundled/bundled") == 1

        # A mixed catalog retains each entry's own label. A truncated catalog
        # must neither change the selection nor lose its truncation notice.
        mixed = [replace(skills[0], source_scope="project", source_kind="native"), *skills[1:]]
        for items, bound in ((mixed, len(mixed)), (skills, 2)):
            options = dict(skills=items, skills_auto_invoke=False, max_items=bound)
            assert build_skill_advertise_block(
                **options, compact_shared_source=True
            ) == build_skill_advertise_block(**options)


def test_named_owl_discovers_extra_tools_without_loading_every_schema(workspace, monkeypatch):
    from alysis_code.agent.tool_discovery import model_visible

    sent = []

    class Recorder(_Model):
        def chat(self, *, messages, tools=None, **kwargs):
            if tools:
                sent.append({t["function"]["name"] for t in tools})
            return super().chat(messages=messages)

    with closing(_Engine(workspace, monkeypatch, Recorder("確認済み"))) as host:
        params = setup(host)
        params["_meta"]["alysis"].update(localCommands=False, managedBrowser=False)
        sid = host.call("session/new", params)["sessionId"]
        session = host.agent._bridge._sessions[sid].agent_session
        assert session.compact_owl_catalog
        assert not host.agent._sessions[sid].owl_profile.general_assistant
        tools = session.tools
        visible = {name for name, tool in tools.items() if model_visible(tool)}
        assert {"fs_read", "tool_search"} <= visible
        assert "shell_run" not in tools
        optional = {name for name, tool in tools.items() if tool.metadata.get("deferred_schema")}
        assert optional and not visible.intersection(optional)
        selected = sorted(optional)[0]
        original = tools[selected]
        page = tools["tool_search"].run({"names": [selected]})
        assert [row["name"] for row in page["tools"]] == [selected]
        assert model_visible(tools[selected]) and tools[selected] is original
        assert "shell_run" not in tools
        host.call("session/prompt", _owl_prompt(sid, "active", "Συνέχισε."))
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        assert {"start_owl_worker", "tool_search", "fs_read"} <= sent[-1]
        assert "shell_run" not in sent[-1]
        host.call("session/load", {**params, "sessionId": sid})
        # Idle sessions can be rebuilt. Discovery and permissions must survive.
        reopened = host.agent._bridge._sessions[sid].agent_session
        assert reopened.compact_owl_catalog
        assert {"tool_search", selected} <= reopened.tools.keys()
        assert "shell_run" not in reopened.tools
        host.call("session/prompt", _owl_prompt(sid, "next", "继续。"))
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        assert len(sent) >= 2
        assert {"start_owl_worker", "tool_search", "fs_read"} <= sent[-1]
        assert "shell_run" not in sent[-1]


def test_an_owl_is_not_told_how_to_repair_code_with_every_message(workspace, monkeypatch):
    """Rules and tools for work on a project cost every message and help with none of them."""
    requests = []

    class Recorder(_Model):
        def chat(self, *, messages, tools=None, **kwargs):
            if tools:
                requests.append((deepcopy(tools), deepcopy(messages)))
            return super().chat(messages=messages)

    with closing(_Engine(workspace, monkeypatch, Recorder("Gern."))) as host:
        params = owned(host)
        params["_meta"]["alysis"]["localCommands"] = True
        sid = host.call("session/new", params)["sessionId"]
        for n, text in enumerate(("Welcher Tag ist heute?", "Fix the failing test in calc.py")):
            host.call("session/prompt", _owl_prompt(sid, f"plain-{n}", text))
            _wait_for_job_workers(host.agent._bridge, timeout=5)
        session = host.agent._bridge._sessions[sid].agent_session

        assert len(requests) == 2
        for tools, messages in requests:
            names = {t["function"]["name"] for t in tools}
            assert "verify_run" not in names
            assert not {name for name in names if name.startswith("subagent_")}
            assert "start_owl_worker" in names  # its own helpers stay
            said = "\n".join(str(m["content"]) for m in messages if m["role"] != "user")
            assert REPRODUCTION_FIRST_CONDITIONAL_DIRECTIVE not in said
            assert "subagent_run" not in said
        # The rare owl that works on code still finds a project's checks.
        found = session.tools["tool_search"].run({"names": ["verify_run"]})
        assert "verify_run" in str(found)
