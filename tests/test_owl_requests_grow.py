"""A provider reads a request anew from the first word that differs from an earlier one. So what an
owl was sent stays where it was, and each request only adds to the last."""

from contextlib import closing

from alysis_code.agent.owl_source_content import SOURCE_GUIDANCE
from alysis_code.llm.types import LLMResponse
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open

workspace = _workspace_fixture
PICTURE = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
FOR_THE_MODEL = {"audience": ["assistant"]}
RECALLED = "Recalled for this message alone: the door code is 4417."


def _requests(workspace, monkeypatch, turns, files=None):
    """What the model is sent in each turn: ``turns`` are (time, settings, message), ``files``
    the attached lists and pictures by turn."""
    sent = []

    class Model(_Model):
        def chat(self, *, messages, **kwargs):
            sent.append([(m["role"], str(m.get("content"))) for m in messages])
            return LLMResponse("Έτοιμο.", [], {})

    with closing(_Engine(workspace, monkeypatch, Model("Έτοιμο."))) as host:
        sid, _session = _open(host)
        for number, (time, settings, message) in enumerate(turns):
            prompt = _owl_prompt(sid, f"turn-{number}", message)
            prompt["prompt"][:0] = [
                {
                    "type": "text",
                    "text": time,
                    "annotations": FOR_THE_MODEL,
                    "_meta": {"alysis": {"keep": True, "owlMoment": True}},
                },
                {
                    "type": "text",
                    "text": settings,
                    "annotations": FOR_THE_MODEL,
                    "_meta": {"alysis": {"keep": True}},
                },
                {"type": "text", "text": RECALLED, "annotations": FOR_THE_MODEL},
            ]
            prompt["_meta"]["alysis"]["keptContext"] = True
            name = (files or {}).get(number, "")
            if name.endswith(".csv"):
                prompt["_meta"]["alysis"]["owlFiles"] = [{"name": name, "text": "a;b\n1;2\n"}]
            elif name:
                prompt["prompt"].append({"type": "image", "mimeType": "image/png", "data": PICTURE})
            before = len(sent)
            host.call("session/prompt", prompt)
            assert _owl_events(host, sid)[-1]["type"] == "turn.done"
            assert len(sent) > before
            sent[before:] = [next(r for r in sent[before:] if ("user", message) in r)]
    return sent


def _asked(request, message):
    return max(i for i, (role, text) in enumerate(request) if role == "user" and text == message)


def test_a_follow_up_begins_with_everything_the_last_request_said(workspace, monkeypatch):
    settings = "Personality: speaks briefly, σύντομα."
    turns = [
        ("Time: 09:01", settings, "Τι καιρό έχει;"),
        ("Time: 09:02", settings, "And tomorrow?"),
        ("Time: 09:04", settings, "Und übermorgen?"),
    ]
    requests = _requests(workspace, monkeypatch, turns)
    for last, following, (_time, _settings, message) in zip(
        requests, requests[1:], turns, strict=False
    ):
        asked = _asked(last, message)
        assert following[: asked + 1] == last[: asked + 1]
    text = str(requests[-1])
    assert text.count(settings) == text.count(RECALLED) == 1
    assert [text.count(time) for time in ("09:01", "09:02", "09:04")] == [1, 1, 1]


def test_a_new_file_or_picture_leaves_earlier_notes_where_they_were(workspace, monkeypatch):
    turns = [(f"Time: 09:0{n}", "Personality: calm.", text) for n, text in enumerate("αβγδ")]
    files = {0: "τιμές.csv", 1: "Umsätze.csv", 2: "picture.png"}
    requests = _requests(workspace, monkeypatch, turns, files)
    for last, following, (_time, _settings, message) in zip(
        requests, requests[1:], turns, strict=False
    ):
        asked = _asked(last, message)
        assert following[: asked + 1] == last[: asked + 1]
    lists = [text for _role, text in requests[-1] if "available to read_owl_csv" in text]
    assert "τιμές.csv" in lists[-1] and "Umsätze.csv" in lists[-1]


def test_changed_settings_leave_nothing_of_the_old_ones(workspace, monkeypatch):
    old, new = "Reference: prices in Χανιά.", "Reference: prices in Köln."
    requests = _requests(
        workspace,
        monkeypatch,
        [("Time: 09:01", old, "Hi"), ("Time: 09:02", old, "Hola"), ("Time: 09:04", new, "你好")],
    )
    assert old in str(requests[1])
    assert old not in str(requests[2]) and str(requests[2]).count(new) == 1
    assert "09:01" not in str(requests[2])


def test_an_owls_standing_rules_stand_before_the_conversation(workspace, monkeypatch):
    [request] = _requests(workspace, monkeypatch, [("Time: 09:01", "Personality: calm.", "Γεια")])
    asked = request.index(("user", "Γεια"))
    assert [i < asked for i, (_role, text) in enumerate(request) if SOURCE_GUIDANCE in text] == [
        True
    ]


def test_what_a_question_about_abilities_must_not_start_is_no_rule_for_other_requests(
    workspace, monkeypatch
):
    """Read alone, "do not schedule work" made owls refuse every reminder they were asked for."""
    [request] = _requests(workspace, monkeypatch, [("Time: 09:01", "Personality: calm.", "Γεια")])
    rules = " ".join(text for role, text in request if role == "system").split(". ")
    limits = [
        rule
        for rule in rules
        if any(act in rule for act in ("schedule work", "scheduling work", "sign-in cards"))
    ]
    assert limits
    assert all(rule.startswith("For a proposal or capability question") for rule in limits)
