"""What an owl's model reads as its rules, in the request it is really sent."""

from contextlib import closing

from alysis_code.llm.types import LLMResponse
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open

workspace = _workspace_fixture


def test_what_a_question_about_abilities_must_not_start_is_no_rule_for_other_requests(
    workspace, monkeypatch
):
    """Read alone, "do not schedule work" made owls refuse every reminder they were asked for."""
    sent = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            sent.append([str(m.get("content")) for m in messages if m["role"] == "system"])
            return LLMResponse("Έτοιμο.", [], {})

    with closing(_Engine(workspace, monkeypatch, Model("Έτοιμο."))) as host:
        sid, _session = _open(host)
        host.call("session/prompt", _owl_prompt(sid, "turn", "Θύμισέ μου κάτι κάθε Δευτέρα"))
        assert _owl_events(host, sid)[-1]["type"] == "turn.done"

    rules = max((" ".join(texts) for texts in sent), key=len).split(". ")
    limits = [
        rule
        for rule in rules
        if any(act in rule for act in ("schedule work", "scheduling work", "sign-in cards"))
    ]
    assert limits
    assert all(rule.startswith("For a proposal or capability question") for rule in limits)
