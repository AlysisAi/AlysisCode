"""A group's turn holds the whole conversation: only the person's words are what was asked for.

Real ACP, session, file tools and finish checks. Only the model is simulated.
"""

from __future__ import annotations

from contextlib import closing

import pytest

from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_session_load import _Engine
from tests.test_acp_session_load import workspace as workspace
from tests.test_owl_file_receipts import _open
from tests.test_owl_file_receipts import owl as owl

ROOMS = [
    (
        "User: @Anna Make me a workbook.\n"
        "Anna: I made it, with a `=SUM(B2:B6)` total in row 7.\n"
        "User: @Olive Γράψε μου μια λίστα με ιδέες.",
        "@Olive Γράψε μου μια λίστα με ιδέες.",
        "=SUM(B2:B6)",
    ),
    (
        "User: @小明 帮我想一句口号。\n小明: 我建议 `让每一天 都更轻松`。\nUser: @Olive 写一份购物清单。",
        "@Olive 写一份购物清单。",
        "让每一天 都更轻松",
    ),
]


def _run(engine, sid, turn, text, asked):
    params = _owl_prompt(sid, turn, text)
    if asked is not None:
        params["_meta"]["alysis"]["owlTurn"]["asked"] = asked
    engine.call("session/prompt", params)
    return "\n".join(str(e.get("text") or e.get("summary") or "") for e in _owl_events(engine, sid))


@pytest.mark.parametrize(("room", "asked", "quoted"), ROOMS, ids=["en-el", "zh"])
def test_what_another_owl_wrote_is_not_what_the_person_asked_for(
    workspace, monkeypatch, owl, room, asked, quoted
):
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [("fs_write", {"path": "ideas.txt", "content": "one\n"})]
        shown = _run(engine, sid, "group", room, asked)
        contract = engine.agent._owl_activity.engine_sessions[sid]._turn_execution_state
        assert owl.reply in shown
        assert quoted not in shown
        assert not contract.acceptance_contract.expectations


def test_what_the_person_quotes_in_a_group_still_counts(workspace, monkeypatch, owl):
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        room = "Anna: Hello `one two three`.\nUser: @Olive write `Καλή χρονιά 2027` in a file."
        owl.steps = [("fs_write", {"path": "ευχή.txt", "content": "Καλή χρονιά 2027\n"})]
        _run(engine, sid, "group", room, "@Olive write `Καλή χρονιά 2027` in a file.")
        session = engine.agent._owl_activity.engine_sessions[sid]
        wanted = session._turn_execution_state.acceptance_contract.expectations
        assert [item.text for item in wanted] == ["Καλή χρονιά 2027"]
        # The next turn of the same session, without the field, is its own request again.
        _run(engine, sid, "chat", "Γράψε `μόνο αυτό εδώ` στο αρχείο.", None)
        assert session.acceptance_instruction is None
