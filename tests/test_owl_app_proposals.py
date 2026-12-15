"""Foreground app options and internal turns have different interactive scope."""

from __future__ import annotations

from contextlib import closing

from alysis_code import hub_apps
from alysis_code.acp.owl_connections import CONNECT_TOOL
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_connection_turns import directory as _directory_fixture

workspace = _workspace_fixture
directory = _directory_fixture


def test_planning_and_internal_turns_with_mixed_interface_language(
    workspace, monkeypatch, directory
):
    offered = []
    monkeypatch.setattr(hub_apps, "load_hub_catalogs", lambda **kwargs: ([], {"loaded": 0}))

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            offered.append({t["function"]["name"] for t in kwargs["tools"] if "function" in t})
            return super().chat(messages=messages, **kwargs)

    model = Model("Θα χρειαζόμουν πρόσβαση στο ημερολόγιο. Δεν έχει αποθηκευτεί τίποτα.")
    with closing(_Engine(workspace, monkeypatch, model)) as host:
        setup = host.setup("")
        setup["_meta"]["alysis"].update(
            apps=True,
            owlTurnEvents=True,
            owlProfile={
                "owlId": "juniper",
                "name": "Alysis Owl",
                "generalAssistant": True,
                "chiefOfStaff": True,
                "otherChoice": "Otra opción",
            },
        )
        sid = host.call("session/new", setup)["sessionId"]
        for i, marker in enumerate(
            ("direct", "assignment", "report", "routine", "no-cards", "direct")
        ):
            prompt = _owl_prompt(
                sid,
                str(i),
                "Πρότεινε τι θα χρειαζόταν για μια εβδομαδιαία αναφορά από το Planner. Καμία ενέργεια.",
            )
            meta = prompt["_meta"]["alysis"]
            if marker != "no-cards":
                meta["owlTurn"]["decisionCards"] = 1
            if marker in {"assignment", "report"}:
                meta["owlCoordination"] = marker
            if marker == "routine":
                meta["owlRoutine"] = True
            host.call("session/prompt", prompt)
            assert _owl_events(host, sid)[-1]["summary"] == model.reply
        assert not any(e["type"] == "connect.requested" for e in _owl_events(host, sid))
    assert len(model.requests) == 6 and directory.lookups == 0
    assert [CONNECT_TOOL in names for names in offered] == [True, False, False, False, False, True]
    system = "\n".join(m["content"] for m in model.requests[0] if m["role"] == "system")
    assert "without accessing accounts or saving anything" in system
    assert "before commenting on access" not in system
    assert "notification" in system
