"""Size of the whole first request a model receives, per surface.

The bootstrap test in test_prompt_payload.py covers the prompt prepared at
session start. These tests measure what is actually sent on the first step of a
turn: system prompt, session context, the person's message, every end-of-request
note and every eagerly offered tool definition. The limits are ratchets set just
above today's size: a change that grows a request must say why, and a change that
shrinks one should lower its limit so the saving stays.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import closing
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from alysis_code import token_budget
from alysis_code.agent.session import create_session
from alysis_code.config import AppConfig
from alysis_code.context.tool_schema_budgeter import DEFAULT_TOOL_SCHEMA_BUDGET_TOKENS
from alysis_code.llm.types import LLMResponse
from tests.test_acp_owl_reload import setup as owl_setup
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace  # noqa: F401 (fixture)
from tests.test_ide_stdio_bridge import _wait_for_job_workers

# Characters of compact JSON (messages + tools); tokens are roughly a quarter.
# Measured on Linux on 2026-12-25: 58,226 (folder), 58,227 (repository),
# 45,448 (owl) and 46,350 (main owl), each limit about 2% above. With the 0.18.14
# fixes joined (2026-12-26) the owl requests measure 47,899 (owl) and 48,801 (main owl).
_DESKTOP_FOLDER_LIMIT = 59_400
_DESKTOP_REPOSITORY_LIMIT = 59_400
# How many tools go with a request depends on the token count, which is exact where the
# vocabulary is on the computer and a high estimate where it isn't. The limits above are for
# the estimate, which puts most tools behind tool_search. With the exact count all of them fit
# the tool budget: 72,571 (folder) and 73,112 (repository) on Linux on 2026-12-27.
_ALL_TOOLS_EXTRA = 15_100
_OWL_LIMIT = 48_900
_MAIN_OWL_LIMIT = 49_800
# macOS and Windows describe their own shell, sandbox and Git rules.
_PLATFORM_ALLOWANCE = {"darwin": 4_500, "win32": 6_500}


class _Vocabulary:
    """Counts close to the real vocabulary, which is a download a test must not depend on."""

    def encode(self, text: str, **_kwargs: Any) -> range:
        return range(len(text) * 10 // 47)


@pytest.fixture(params=[False, True], ids=["estimated", "exact"])
def exact_count(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    encoder = _Vocabulary() if request.param else None
    monkeypatch.setattr(token_budget, "_token_encoder", lambda: encoder)
    return request.param


def _chars(request: dict[str, Any]) -> int:
    compact = {"separators": (",", ":"), "ensure_ascii": False}
    return len(json.dumps(request["messages"], **compact)) + len(
        json.dumps(request["tools"] or [], **compact)
    )


def _first_desktop_request(root: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    monkeypatch.setenv("ALYSIS_CONFIG_DIR", os.fspath(root.parent / "config"))
    monkeypatch.setenv("ALYSIS_DATA_DIR", os.fspath(root.parent / "data"))
    captured: list[dict[str, Any]] = []

    class Recorder:
        model = "gpt-6-luna"
        temperature = None

        def chat(self, *, messages, tools=None, **_kwargs):
            captured.append({"messages": deepcopy(messages), "tools": deepcopy(tools)})
            return LLMResponse(content="Done.", tool_calls=[], raw={})

    # The desktop bridge runs turns non-interactively with the default eager tool budget.
    session = create_session(
        cfg=AppConfig(model="gpt-6-luna"),
        root=root,
        mode="auto",
        yes=True,
        max_steps=None,
        no_log=True,
        client_override=Recorder(),
        non_interactive=True,
        eager_tool_schema_budget_tokens=DEFAULT_TOOL_SCHEMA_BUDGET_TOKENS,
        enable_chat_turn_step_budget=True,
    )
    try:
        session.run_turn("Summarize notes.txt in two sentences.")
    finally:
        session.close()
    return captured[0]


def test_first_request_in_an_ordinary_folder_stays_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property, exact_count: bool
) -> None:
    root = tmp_path / "folder"
    root.mkdir()
    (root / "notes.txt").write_text("Meeting moved to Friday.\n", encoding="utf-8")
    size = _chars(_first_desktop_request(root, monkeypatch))
    record_property("first_request_chars", size)
    limit = _DESKTOP_FOLDER_LIMIT + (_ALL_TOOLS_EXTRA if exact_count else 0)
    assert size <= limit + _PLATFORM_ALLOWANCE.get(sys.platform, 0)


def test_first_request_in_a_repository_stays_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record_property, exact_count: bool
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.txt").write_text("Meeting moved to Friday.\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    size = _chars(_first_desktop_request(root, monkeypatch))
    record_property("first_request_chars", size)
    limit = _DESKTOP_REPOSITORY_LIMIT + (_ALL_TOOLS_EXTRA if exact_count else 0)
    assert size <= limit + _PLATFORM_ALLOWANCE.get(sys.platform, 0)


def _context(text: str, **meta: Any) -> dict[str, Any]:
    block: dict[str, Any] = {
        "type": "text",
        "text": text,
        "annotations": {"audience": ["assistant"]},
    }
    if meta:
        block["_meta"] = {"alysis": meta}
    return block


def _owl_prompt(session_id: str, text: str) -> dict[str, Any]:
    clock = "Current time when this message was sent: Friday, 2026-12-25 10:00 (UTC+00:00)."
    return {
        "sessionId": session_id,
        "prompt": [_context(clock), {"type": "text", "text": text}],
        "_meta": {
            "alysis": {
                "owlTurn": {"v": 1, "turnId": "t1", "owlId": "juniper"},
                "owlSource": {"id": "m1"},
            }
        },
    }


@pytest.mark.parametrize(
    ("main_owl", "limit"), [(False, _OWL_LIMIT), (True, _MAIN_OWL_LIMIT)], ids=["owl", "main-owl"]
)
def test_first_owl_request_stays_bounded(
    workspace: Path,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    record_property,
    main_owl: bool,
    limit: int,
) -> None:
    requests: list[dict[str, Any]] = []

    class Recorder(_Model):
        def chat(self, *, messages, tools=None, **kwargs):
            requests.append({"messages": deepcopy(messages), "tools": deepcopy(tools or [])})
            return super().chat(messages=messages)

    with closing(_Engine(workspace, monkeypatch, Recorder("Sure."))) as host:
        params = owl_setup(host)
        info = params["_meta"]["alysis"]
        info.update(localCommands=False, managedBrowser=False, owlId="juniper", apps=True)
        profile = info["owlProfile"]
        profile.update(name="Juniper", title="Travel planner", userName="Ren", timezone="UTC")
        if main_owl:
            profile.update(name="Alysis Owl", title="", generalAssistant=True, chiefOfStaff=True)
        session_id = host.call("session/new", params)["sessionId"]
        host.call("session/prompt", _owl_prompt(session_id, "Can you suggest a weekend trip?"))
        _wait_for_job_workers(host.agent._bridge, timeout=5)
    size = _chars(requests[0])
    record_property("first_request_chars", size)
    assert size <= limit + _PLATFORM_ALLOWANCE.get(sys.platform, 0)
