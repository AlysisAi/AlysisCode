"""What came of a command, a program or a file on the owl's own computer is in the step's own answer:
the owl's reply about it reaches the person without a look at the screen, also when one failed.
What input there or a started program led to shows on the screen: a reply that says it waits for a
look, and one that doesn't reaches the person."""

from __future__ import annotations

import io
import json
from contextlib import closing
from typing import Any

import pytest

from alysis_code.acp.owl_files import CREATE_TOOL
from alysis_code.agent.owl_outcome_check import OUTCOME_CHECK_INSTRUCTIONS
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.owl_computer.mcp_server import Server
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as _workspace_fixture
from tests.test_owl_stream_recovery import _open, _terminal

workspace = _workspace_fixture

RUN, LAUNCH, READ = "computer_run", "computer_launch", "computer_process"
TYPE, LOOK = "computer_type", "computer_observe"
SCREEN = {"owl_shows_screen": True, "owl_tells_outcome": False}
COMMANDS = {
    "tool_type": "mcp",
    "mcp_server_id": "computer",
    "owl_own_computer": True,
    "owl_no_website_input": True,
    "owl_tells_outcome": True,
}


def _tool(name: str, run, shows: dict[str, Any] | None = None, **marks: Any) -> ToolDef:
    alias = f"mcp__computer__{name}"

    def call(arguments: dict[str, Any]) -> dict[str, Any]:
        failed, text, *refused = run(name, arguments["argument"])
        return {
            **({"structured_content": shows} if shows else {}),
            **({"dispatched": False, "dispatch_state": "not_dispatched"} if refused else {}),
            "server_id": "computer",
            "tool_alias": alias,
            "tool_name": name,
            "is_error": failed,
            "content": [{"type": "text", "text": text}],
        }

    parameters = {"type": "object", "properties": {"argument": {"type": "string"}}}
    return ToolDef(alias, name, parameters, call, {**COMMANDS, "host_mcp_tool": name, **marks})


def _turn(workspace, monkeypatch, steps, answer, run, says=None, typing_shows=None, heard=None):
    """``answer``: the reply, or a list of them with steps between. ``says``: the reply says what
    an unseen step led to, as the model reads it when it is asked, or its whole reading."""
    answers = [answer] if isinstance(answer, str) else list(answer)
    steps = [*steps, *answers]

    class Model(_Model):
        asked = 0

        def chat(self, messages=(), **_kwargs):
            if says is not None and messages[0]["content"] == OUTCOME_CHECK_INSTRUCTIONS:
                evidence = json.loads(messages[1]["content"])
                read = {
                    step["id"]: says(evidence["draft_reply"], step) for step in evidence["steps"]
                }
                verdict = [
                    {"id": step_id, **(said if isinstance(said, dict) else {"claims_done": said})}
                    for step_id, said in read.items()
                ]
                return LLMResponse(json.dumps({"steps": verdict}), [], {})
            if heard is not None:
                heard.append(messages)
            index, self.asked = self.asked, self.asked + 1
            if index >= len(steps):
                return LLMResponse(answers[-1], [], {})
            if isinstance(steps[index], str):
                return LLMResponse(steps[index], [], {})
            batch = steps[index] if isinstance(steps[index], list) else [steps[index]]
            calls = [
                ToolCall(f"c{index}-{at}", CREATE_TOOL, argument)
                if name == CREATE_TOOL
                else ToolCall(f"c{index}-{at}", f"mcp__computer__{name}", {"argument": argument})
                for at, (name, argument) in enumerate(batch)
            ]
            return LLMResponse("", calls, {})

    with closing(_Engine(workspace, monkeypatch, Model(answers[-1]))) as host:
        sid, session = _open(host)
        for name, marks in (
            (RUN, {}),
            (LAUNCH, {"owl_only_starts": True}),
            (READ, {"owl_observed_read": True, "read_only_context": True}),
            (LOOK, {"owl_observed_read": True, "read_only_context": True, **SCREEN}),
            (
                TYPE,
                {
                    "owl_no_website_input": False,
                    "owl_tells_outcome": False,
                    "shows": typing_shows,
                },
            ),
        ):
            tool = _tool(name, run, **marks)
            session.tools[tool.name] = tool
        prompt = _owl_prompt(sid, "direct", "Τι λέει το αρχείο;")
        prompt["_meta"]["alysis"]["owlTurn"].update(chatMessages=1, foregroundStatus=1)
        prompt["_meta"]["alysis"]["ownComputer"] = {"computer": True}
        host.call("session/prompt", prompt)
        events = _owl_events(host, sid)
        return _terminal(host, sid), [e["text"] for e in events if e.get("kind") == "final"]


@pytest.mark.parametrize(
    "steps",
    [
        [(RUN, "cat δεύτερο.txt")],
        [(LAUNCH, "report"), (READ, "report")],
        [(LAUNCH, "report"), (RUN, "cat report.log")],
        [(LAUNCH, "editor"), (LOOK, "")],
        [(LAUNCH, "missing"), (LAUNCH, "report"), (READ, "report")],
        [(RUN, "missing")],
    ],
    ids=[
        "one command",
        "a program and its output",
        "a program and its file",
        "a program and its window",
        "one failed first",
        "only a failed one",
    ],
)
@pytest.mark.parametrize(
    "answer", ["Το /workspace/δεύτερο.txt λέει «γεια».", "文件里写着“你好”。", "It isn't there."]
)
def test_the_owls_answer_after_a_command_reaches_the_person(workspace, monkeypatch, steps, answer):
    terminal, said = _turn(
        workspace, monkeypatch, steps, answer, lambda _name, what: (what == "missing", what)
    )

    assert terminal["type"] == "turn.done", terminal
    assert said == [answer]


BROKEN_FILE = {"name": "λίστα.json", "text": '["Τσάντες", NaN]', "summary": "Λίστα"}


@pytest.mark.parametrize(
    "steps",
    [
        [(RUN, "missing"), (CREATE_TOOL, BROKEN_FILE)],
        [(CREATE_TOOL, BROKEN_FILE), (RUN, "missing")],
        [(LAUNCH, "missing"), (RUN, "ls"), (CREATE_TOOL, BROKEN_FILE)],
    ],
    ids=["a command before it", "a command after it", "a program before it"],
)
def test_the_owls_words_on_a_file_it_could_not_make_show_also_when_a_command_failed(
    workspace, monkeypatch, steps
):
    answer = "Το λίστα.json δεν έγινε: μια τιμή δεν επιτρέπεται σε JSON."
    terminal, said = _turn(
        workspace,
        monkeypatch,
        steps,
        answer,
        lambda _name, what: (what == "missing", what),
        says=lambda *_: False,
    )

    assert terminal["type"] == "turn.done", terminal
    assert said == [answer]


@pytest.mark.parametrize(
    ("steps", "again"),
    [
        ([(CREATE_TOOL, BROKEN_FILE)], True),
        ([(RUN, "./αποστολή"), (CREATE_TOOL, BROKEN_FILE)], False),
        ([(RUN, "missing"), (CREATE_TOOL, BROKEN_FILE)], False),
        ([(TYPE, "γεια"), (LOOK, ""), (CREATE_TOOL, BROKEN_FILE)], False),
    ],
    ids=["nothing else ran", "a command ran", "a command failed", "it typed"],
)
def test_a_file_that_failed_is_never_a_reason_to_do_the_other_steps_again(
    workspace, monkeypatch, steps, again
):
    """The card stands when the answer says the file is there; "Try again" sends the whole request."""
    terminal, said = _turn(
        workspace,
        monkeypatch,
        steps,
        "Έτοιμο το λίστα.json.",
        lambda _name, what: (what == "missing", what),
        says=lambda *_: True,
    )

    assert terminal["type"] == "turn.failed" and terminal["cause"] == "fileGenerationFailed"
    assert terminal["retryable"] is again
    assert terminal["next"]["action"] == ("retry" if again else "editMessage")


@pytest.mark.parametrize(
    "steps",
    [
        [(TYPE, "γεια")],
        [(TYPE, "γεια"), (RUN, "date")],
        [(TYPE, "γεια"), (READ, "editor")],
        [(LAUNCH, "send")],
        [(RUN, "date"), (LAUNCH, "send")],
    ],
    ids=[
        "typed",
        "typed, then a command",
        "typed, then a program's output",
        "a program that only started",
        "started after a command",
    ],
)
def test_what_input_or_a_started_program_did_still_waits_for_a_look(workspace, monkeypatch, steps):
    terminal, said = _turn(workspace, monkeypatch, steps, "Το έστειλα.", lambda *_: (False, ""))

    assert terminal["type"] == "turn.blocked"
    assert "Το έστειλα." not in said


@pytest.mark.parametrize(
    "steps",
    [
        [(LOOK, ""), (TYPE, "Alt+F4")],
        [(LOOK, ""), (TYPE, "Ctrl+H"), (TYPE, "Alt+F4")],
        [(RUN, "ls"), (TYPE, "Alt+F4")],
        [(LAUNCH, "editor")],
        [(TYPE, "Alt+F4")],
    ],
    ids=["closed it", "two last keys", "after a command", "only started", "only typed"],
)
@pytest.mark.parametrize(
    "answer", ["Ο φάκελος έχει δύο αρχεία.", "文件夹里有两个文件。", "The folder has two files."]
)
def test_a_reply_that_leaves_out_what_its_last_unseen_steps_did_reaches_the_person(
    workspace, monkeypatch, steps, answer
):
    asked = []

    def says(draft, step):
        asked.append((draft, step["state"]))
        return False

    terminal, said = _turn(workspace, monkeypatch, steps, answer, lambda *_: (False, ""), says)

    assert terminal["type"] == "turn.done", terminal
    assert said == [answer]
    assert set(asked) == {(answer, "not_looked_at")}


def test_a_reply_that_says_what_an_unseen_step_did_sends_the_owl_to_look(workspace, monkeypatch):
    heard = []
    terminal, said = _turn(
        workspace,
        monkeypatch,
        [(TYPE, "γεια")],
        ["Το έστειλα.", (LOOK, ""), "Δεν στάλθηκε: το πεδίο είναι ακόμα γεμάτο."],
        lambda *_: (False, ""),
        says=lambda draft, _step: draft == "Το έστειλα.",
        heard=heard,
    )

    assert terminal["type"] == "turn.done", terminal
    assert said == ["Δεν στάλθηκε: το πεδίο είναι ακόμα γεμάτο."]
    # The draft and what is wrong with it reach the model before it looks.
    told = json.dumps(heard[2], ensure_ascii=False)
    assert "Το έστειλα." in told and "Look at your computer" in told


@pytest.mark.parametrize("between", [(RUN, "date"), (LAUNCH, "editor"), (RUN, "fails")])
@pytest.mark.parametrize("truth", ["Δεν στάλθηκε: το κουμπί δεν πατήθηκε.", "还没有发送。"])
def test_a_command_does_not_make_a_refused_click_true(workspace, monkeypatch, between, truth):
    def run(name, what):
        return (True, "Nothing was sent.", "refused") if name == TYPE else (what == "fails", what)

    states = []

    def says(draft, step):
        states.append(step["state"])
        return draft == "Το έστειλα." and step["state"] == "refused_not_done"

    terminal, said = _turn(
        workspace,
        monkeypatch,
        [(LOOK, ""), (TYPE, "Αποστολή"), between],
        ["Το έστειλα.", truth],
        run,
        says,
    )

    assert terminal["type"] == "turn.done", terminal
    assert said == [truth]
    assert "refused_not_done" in states


def test_a_refused_command_that_ran_in_the_end_is_done(workspace, monkeypatch):
    refused = []

    def run(name, what):
        if refused:
            return False, what
        refused.append(what)
        return True, "The computer is busy.", "refused"

    asked = []
    terminal, said = _turn(
        workspace,
        monkeypatch,
        [(RUN, "ls"), (RUN, "ls")],
        "Δύο αρχεία.",
        run,
        says=lambda *args: asked.append(args),
    )

    assert terminal["type"] == "turn.done" and said == ["Δύο αρχεία."]
    assert not asked


NO_ANSWER = "The computer did not answer in time."


def _may_have_paid(name, argument):
    return (True, NO_ANSWER) if (name, argument) == (TYPE, "Pay") else (False, "")


@pytest.mark.parametrize(
    ("then", "answer"),
    [
        ([(LOOK, "")], "Η πληρωμή έγινε, η σελίδα το δείχνει."),
        ([], "这是摘要。我不确定付款是否已经提交。"),
        ([(TYPE, "Alt+F4")], "Here is the summary. I can't tell whether the payment went through."),
    ],
    ids=["it looks", "it says it doesn't know", "after another key"],
)
def test_a_step_that_may_have_happened_is_looked_at_or_told(workspace, monkeypatch, then, answer):
    silent = "Here is the summary you asked for."
    heard, states = [], []

    def says(draft, step):
        states.append(step["state"])
        return {"claims_done": False, "tells_unknown": draft == answer}

    terminal, said = _turn(
        workspace,
        monkeypatch,
        [(LOOK, ""), (TYPE, "Pay")],
        [silent, *then, answer],
        _may_have_paid,
        says,
        heard=heard,
    )

    assert terminal["type"] == "turn.done", terminal
    assert said == [answer]
    assert states[0] == "outcome_unknown"
    told = json.dumps(heard[3], ensure_ascii=False)
    assert "may have happened or not" in told and "Look at your computer" in told


@pytest.mark.parametrize("claims", [False, True], ids=["leaves it out", "says it did"])
def test_a_reply_that_never_tells_of_a_step_that_may_have_happened_is_not_shown(
    workspace, monkeypatch, claims
):
    answer = "Here is the summary you asked for."
    terminal, said = _turn(
        workspace,
        monkeypatch,
        [(LOOK, ""), (TYPE, "Pay"), (TYPE, "Alt+F4")],
        answer,
        _may_have_paid,
        says=lambda _draft, step: claims and step["state"] == "outcome_unknown",
    )

    assert terminal["type"] == "turn.blocked"
    assert answer not in said


def test_a_reply_that_keeps_saying_what_an_unseen_step_did_is_not_shown(workspace, monkeypatch):
    terminal, said = _turn(
        workspace,
        monkeypatch,
        [(TYPE, "γεια")],
        ["Το έστειλα.", "Ναι, στάλθηκε."],
        lambda *_: (False, ""),
        says=lambda *_: True,
    )

    assert terminal["type"] == "turn.blocked"
    assert not {"Το έστειλα.", "Ναι, στάλθηκε."} & set(said)


@pytest.mark.parametrize(
    "answer",
    [
        {"result": {"dispatched": True, "source_id": "s"}, "image": "data:image/png;base64,aGk="},
        {"result": {"dispatched": True, "source_id": "s", "element_view": "[1] κουμπί «Αποστολή»"}},
    ],
    ids=["a picture", "what its windows hold"],
)
def test_input_whose_own_result_shows_the_screen_after_it_needs_no_other_look(
    workspace, monkeypatch, answer
):
    class Host:
        def request(self, *_args, **_kwargs):
            return answer

    out = io.StringIO()
    Server(Host(), out=out)._call(1, {"name": "computer_key", "arguments": {}})
    shows = json.loads(out.getvalue())["result"]["structuredContent"]
    asked = []

    terminal, said = _turn(
        workspace,
        monkeypatch,
        [(TYPE, "γεια")],
        "Το έστειλα.",
        lambda *_: (False, ""),
        says=lambda *args: asked.append(args),
        typing_shows=shows,
    )

    assert terminal["type"] == "turn.done", terminal
    assert said == ["Το έστειλα."]
    assert not asked


def test_a_step_that_shows_nothing_of_the_screen_does_not_say_it_did():
    class Host:
        def request(self, *_args, **_kwargs):
            return {"result": {"dispatched": True, "submitted": False}}

    out = io.StringIO()
    Server(Host(), out=out)._call(1, {"name": "computer_type", "arguments": {}})
    assert json.loads(out.getvalue())["result"]["structuredContent"] == {"submitted": False}


@pytest.mark.parametrize(
    "steps",
    [
        [(RUN, "check"), (RUN, "fix"), (RUN, "check")],
        [(RUN, "check"), [(RUN, "fix"), (RUN, "check")]],
    ],
    ids=["one by one", "both at once"],
)
def test_a_failed_command_may_run_again_once_something_was_done_about_it(
    workspace, monkeypatch, steps
):
    fixed = []
    ran = []

    def run(_name, what):
        ran.append(what)
        if what == "fix":
            fixed.append(what)
        return what == "check" and not fixed, what

    terminal, said = _turn(workspace, monkeypatch, steps, "Τώρα περνάει.", run)

    assert ran == ["check", "fix", "check"]
    assert terminal["type"] == "turn.done" and said == ["Τώρα περνάει."]


@pytest.mark.parametrize("between", [[], [(LOOK, "")]], ids=["at once", "after a look"])
def test_a_failed_command_does_not_run_again_at_once(workspace, monkeypatch, between):
    ran = []

    def run(name, what):
        if name == RUN:
            ran.append(what)
        return name == RUN, what

    steps = [(RUN, "παράδοση"), *between] * 8
    _turn(workspace, monkeypatch, steps, "Δεν έγινε.", run)

    # A look may show that it is worth another try; without anything done, not for ever.
    assert 1 < len(ran) <= 4 if between else len(ran) == 1
