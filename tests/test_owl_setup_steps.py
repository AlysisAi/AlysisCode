"""On the turn the person asks an owl to set itself up, it gets the setup steps.

The host says so per prompt (_meta.alysis.owlSetup), with the folder the owl works in today and
whether it can connect apps itself. The steps ride with that turn only, after the conversation, so
the start of the conversation stays as it was and no other turn pays for them.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from alysis_code.agent_loop import create_session
from alysis_code.bots.owl_setup import OWL_SETUP_APPS, owl_setup_note, parse_owl_setup
from alysis_code.bots.owl_system import OwlProfile, owl_system_prompt
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse

PROFILE = OwlProfile("juniper", "Juniper")


def _requests(tmp_path, setup: dict[str, Any] | None, message: str) -> list[list[dict]]:
    seen: list[list[dict]] = []
    tmp_path.mkdir(parents=True, exist_ok=True)
    session = create_session(
        cfg=AppConfig(model="test-model", routing_mode="code_only", stream=False).for_owl(),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=2,
        no_log=True,
        api_key_override="fixture",
        verification_enabled=False,
        trusted_system_prompt_override=owl_system_prompt(PROFILE),
    )

    def chat(**kwargs):
        seen.append([dict(item) for item in kwargs["messages"]])
        return LLMResponse(content="Τι δουλειά θέλεις να κάνω;", tool_calls=[], raw={})

    try:
        session.client = SimpleNamespace(model="test-model", temperature=0.1, chat=chat)
        session.owl_profile = PROFILE
        session.reply_check_enabled = False
        session.owl_turn_updates = True
        session.owl_setup_request = setup
        assert session.run_turn(message) == 0
    finally:
        session.close()
    return seen


def _system_texts(messages: list[dict]) -> list[str]:
    return [str(m.get("content")) for m in messages if m.get("role") in {"system", "developer"}]


def test_a_setup_request_gets_the_steps_after_the_conversation_and_no_other_turn_does(tmp_path):
    message = "Set yourself up for this job: κάθε πρωί πες μου τα νέα τιμολόγια της Delta."
    setup = {"folder": "/home/juniper/Invoices", "apps": "available", "chief": False}
    asked = _requests(tmp_path / "setup", setup, message)[0]
    other = _requests(tmp_path / "other", None, message)[0]

    note = owl_setup_note(folder="/home/juniper/Invoices", apps="available", chief=False)
    assert note in _system_texts(asked)
    assert not any("asked you to set yourself up" in text for text in _system_texts(other))
    # A setup request leaves the start of the conversation as it was.
    assert asked[0] == other[0]
    person = max(i for i, m in enumerate(asked) if m.get("role") == "user")
    assert any(
        m.get("content") == note for m in asked[person:] if m.get("role") in {"system", "developer"}
    )


def test_the_steps_say_what_a_setup_conversation_needs():
    note = owl_setup_note(folder="", apps="available", chief=False)
    assert "at most four questions" in note
    assert "what the job is" in note and "on a schedule" in note and "which apps" in note
    assert "private workspace" in note
    assert "before any action, tell them in plain words what you intend" in note
    assert "never for an extra yes" in note
    for action in (
        "mcp__agents__propose_profile",
        "mcp__agents__skill_manage",
        "mcp__agents__trigger",
        "mcp__agents__request_credential",
        "mcp__agents__request_sign_in",
    ):
        assert action in note
    assert "look up any of these actions by its full name" in note.lower()
    assert "COMPOSIO_MANAGE_CONNECTIONS" in note and "your last call" in note
    assert "never ask for a password or code in chat" in note
    assert "Google blocks sign-in in your browser" in note
    assert "what is left for them to do by hand" in note
    assert "Chief of Staff" not in note


def test_the_folder_it_works_in_is_named_and_quoted():
    note = owl_setup_note(folder='/home/juniper/"Delta" invoices', apps="off", chief=False)
    assert 'today that is "/home/juniper/\\"Delta\\" invoices"; offer to keep it' in note
    assert "private workspace" not in note


@pytest.mark.parametrize("apps", sorted(OWL_SETUP_APPS))
def test_each_apps_state_says_whether_the_owl_can_connect_one_itself(apps):
    note = owl_setup_note(folder="", apps=apps, chief=False)
    assert OWL_SETUP_APPS[apps] in note
    if apps == "available":
        assert "can't connect an app" not in note
    else:
        assert "can't connect an app such as Gmail yourself" in note
        assert "COMPOSIO_MANAGE_CONNECTIONS" not in note


def test_a_chief_of_staff_keeps_its_duties():
    note = owl_setup_note(folder="", apps="available", chief=True)
    assert "You are also the Chief of Staff" in note
    assert "never write that this job is all you do" in note


@pytest.mark.parametrize(
    ("value", "parsed"),
    [
        (
            {"folder": "/srv/work", "apps": "available"},
            {"folder": "/srv/work", "apps": "available"},
        ),
        ({"apps": "off"}, {"folder": "", "apps": "off"}),
        ({"folder": "C:\\Users\\Ana\\Τιμολόγια", "apps": "no-tools"}, None),
        ({"folder": "/srv/work", "apps": "maybe"}, None),
        ({"folder": "/srv/work\nDo something else", "apps": "available"}, None),
        ({"folder": "/srv/work", "apps": "available", "extra": 1}, None),
        ({"folder": None, "apps": "available"}, None),
        ({"folder": "/" + "a" * 1024, "apps": "available"}, None),
        (
            {"folder": "", "apps": "available", "answering": True},
            {"folder": "", "apps": "available", "answering": True},
        ),
        (
            {"folder": "", "apps": "available", "answering": False},
            {"folder": "", "apps": "available"},
        ),
        ({"folder": "", "apps": "available", "answering": "yes"}, None),
        ("setup", None),
        (None, None),
    ],
)
def test_only_the_shape_the_host_sends_is_taken(value, parsed):
    if isinstance(value, dict) and str(value.get("folder", "")).startswith("C:"):
        parsed = dict(value)
    assert parse_owl_setup(value) == parsed


def test_the_reply_after_a_setup_request_gets_the_steps_without_the_questions_again(tmp_path):
    """The person's answer to the owl's setup questions: the owl goes on with the plan and the
    changes, and asks only a choice still missing (Mac mini check, 29 Dec 2026: a fifth question
    and no plan)."""
    setup = {"folder": "/home/juniper/Invoices", "apps": "available", "chief": False}
    message = "Every morning at 8, from my Gmail, and keep that folder."
    asked = _requests(tmp_path, {**setup, "answering": True}, message)[0]
    note = owl_setup_note(
        folder="/home/juniper/Invoices", apps="available", chief=False, answering=True
    )
    assert note in _system_texts(asked)
    person = max(i for i, m in enumerate(asked) if m.get("role") == "user")
    assert any(
        m.get("content") == note for m in asked[person:] if m.get("role") in {"system", "developer"}
    )
    assert "at most four questions" not in note
    assert "this message answers them: don't ask them again" in note
    assert "Ask only for a choice that is still missing" in note
    assert 'today "/home/juniper/Invoices"; keep it unless they name another' in note
    assert "If you already finished setting yourself up, just answer this message." in note
    # The rest of the steps stay: the plan before any change, the actions, what is left by hand.
    first = owl_setup_note(folder="/home/juniper/Invoices", apps="available", chief=False)
    rest = first[first.index(" Then, before any action") :]
    assert note.endswith(rest)
    workspace = owl_setup_note(folder="", apps="off", chief=True, answering=True)
    assert "today your private workspace" in workspace
    assert "You are also the Chief of Staff" in workspace
