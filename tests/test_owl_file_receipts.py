"""An owl's own file steps: the Engine makes the change itself, so it says what became of it.

Real ACP, session and file tools. Only the model is simulated.
"""

from __future__ import annotations

import json
import subprocess
import time
from contextlib import closing

import pytest

from alysis_code.agent import tools_assembly
from alysis_code.agent.owl_outcome_check import OUTCOME_CHECK_INSTRUCTIONS
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.person_request import FILE_CHANGE_TOOLS
from tests.test_acp_agent import _owl_events, _owl_prompt
from tests.test_acp_owl_reload import load, setup
from tests.test_acp_session_load import _Engine, _Model
from tests.test_acp_session_load import workspace as workspace

ANSWER = "Έτοιμο, αυτό έκανα με τις σημειώσεις σου."
PATCH = "--- a/{0}\n+++ b/{0}\n@@ -1 +1 @@\n-{1}\n+two\n"
STEPS = {
    "fs_write": {"path": "σημειώσεις/ιδέες.txt", "content": "ένα\n"},
    "fs_edit": {
        "path": "笔记.txt",
        "edits": [{"op": "replace", "target": "one", "replacement": "δύο"}],
    },
    "fs_copy": {"source_path": "笔记.txt", "destination_path": "copia.txt"},
    "fs_move": {"source_path": "笔记.txt", "destination_path": "Entwürfe/notiz.txt"},
    "fs_mkdir": {"path": "Ταξίδια/2027"},
    "fs_delete": {"path": "笔记.txt"},
    "git_apply_patch": {"patch": PATCH.format("笔记.txt", "one")},
}


class _Owl(_Model):
    """Takes ``steps`` one at a time, then answers. Asked whether a draft claims an undone step,
    it says so for each draft in ``claims``."""

    def __init__(self) -> None:
        super().__init__(ANSWER)
        self.steps: list[tuple[str, dict]] = []
        self.answers: list[str] = []
        self.claims: set[str] = set()
        self.checked: list[list[dict]] = []
        self.changed: list[list[list[str]]] = []
        self.serial = 0

    def chat(self, *, messages, **_kwargs):
        if messages[0]["content"] == OUTCOME_CHECK_INSTRUCTIONS:
            evidence = json.loads(messages[1]["content"])
            self.checked.append(evidence["steps"])
            self.changed.append([step["changed"] for step in evidence["file_steps"]])
            claims = evidence["draft_reply"] in self.claims
            verdict = [
                {"id": step["id"], "claims_done": claims, "sentence": None}
                for step in evidence["steps"]
            ]
            return LLMResponse(content=json.dumps({"steps": verdict}), tool_calls=[], raw={})
        if self.steps:
            self.serial += 1
            name, arguments = self.steps.pop(0)
            call = ToolCall(f"step-{self.serial}", name, arguments)
            return LLMResponse(content="", tool_calls=[call], raw={})
        reply = self.answers.pop(0) if self.answers else self.reply
        return LLMResponse(content=reply, tool_calls=[], raw={})


@pytest.fixture
def owl(workspace, monkeypatch):
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    (workspace / "笔记.txt").write_text("one\n", encoding="utf-8")
    return _Owl()


def _open(engine, sid=None):
    params = setup(engine)
    if sid is None:
        sid = engine.call("session/new", params)["sessionId"]
    else:
        load(engine, sid, params)
    engine.call("session/set_mode", {"sessionId": sid, "modeId": "auto"})
    return sid


def _ask(engine, sid, turn):
    """Send one request, allow each step its card asks about, and return the turn's events."""
    request = engine.request("session/prompt", _owl_prompt(sid, turn, "Τακτοποίησε τα."))
    answered: set[int] = set()
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        for message in list(engine.out.messages):
            if message.get("method") == "session/request_permission":
                if message["id"] not in answered:
                    answered.add(message["id"])
                    option = next(
                        o for o in message["params"]["options"] if o["kind"] == "allow_once"
                    )
                    outcome = {"outcome": "selected", "optionId": option["optionId"]}
                    reply = {"jsonrpc": "2.0", "id": message["id"], "result": {"outcome": outcome}}
                    engine._to_agent.write(json.dumps(reply) + "\n")
                    engine._to_agent.flush()
            elif message.get("id") == request and "method" not in message:
                assert "error" not in message, message
                return _owl_events(engine, sid)
        time.sleep(0.02)
    raise AssertionError("The turn did not end.")


def _shown(events, answer=ANSWER) -> bool:
    return any(e["type"] == "message.delta" and e.get("text") == answer for e in events)


# A picture is asked for from an image service: test_owl_pictures.py.
@pytest.mark.parametrize("tool", sorted(FILE_CHANGE_TOOLS - {"image_generate"}))
def test_the_owls_answer_shows_after_each_kind_of_file_change(workspace, monkeypatch, owl, tool):
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        if tool == "git_apply_patch":
            subprocess.run(["git", "init", "-q", str(workspace)], check=True)
        before = {p: p.read_bytes() for p in workspace.rglob("*.txt")}
        folders = {p for p in workspace.rglob("*") if p.is_dir() and ".git" not in p.parts}
        owl.steps = [(tool, STEPS[tool])]
        events = _ask(engine, sid, "change")
    assert {p: p.read_bytes() for p in workspace.rglob("*.txt")} != before or folders != {
        p for p in workspace.rglob("*") if p.is_dir() and ".git" not in p.parts
    }
    assert events[-1]["type"] == "turn.done", events[-1]
    assert events[-1]["summary"] == ANSWER
    assert "verification" in {proof["kind"] for proof in events[-1]["proof"]}
    assert _shown(events)
    # A step that worked needs no second look at the answer.
    assert owl.checked == []


REFUSED = {
    "the text isn't there": (
        "fs_edit",
        {
            "path": "笔记.txt",
            "edits": [{"op": "replace", "target": "三", "replacement": "δύο"}],
        },
    ),
    "no such file": ("fs_delete", {"path": "δεν υπάρχει.txt"}),
    "none of the files": ("fs_delete", {"paths": ["δεν υπάρχει.txt", "nada.txt"]}),
    "a folder": ("fs_delete", {"path": "Ταξίδια"}),
    "outside its folder": ("fs_write", {"path": "../ιδέες.txt", "content": "ένα\n"}),
    "a file is in the way": (
        "fs_move",
        {"source_path": "笔记.txt", "destination_path": "copia.txt"},
    ),
    "a patch that doesn't fit": ("git_apply_patch", {"patch": PATCH.format("笔记.txt", "三")}),
}


@pytest.mark.parametrize("case", sorted(REFUSED))
def test_the_owls_answer_shows_after_a_file_step_that_changed_nothing(
    workspace, monkeypatch, owl, case
):
    (workspace / "copia.txt").write_text("dos\n", encoding="utf-8")
    (workspace / "Ταξίδια").mkdir()
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [REFUSED[case]]
        events = _ask(engine, sid, "refused")
    assert (workspace / "笔记.txt").read_text(encoding="utf-8") == "one\n"
    assert events[-1]["type"] == "turn.done", events[-1]
    assert _shown(events)
    # The owl's answer was read against the step that changed nothing, and its reason.
    [[step]] = owl.checked
    assert (step["tool"], step["state"]) == (REFUSED[case][0], "files_not_changed")
    assert step["result"]


@pytest.mark.parametrize(
    ("steps", "changed"),
    [
        ([REFUSED["no such file"]], [[]]),
        # Another change, after it or before it, doesn't make it true.
        ([REFUSED["no such file"], ("fs_mkdir", STEPS["fs_mkdir"])], [[], ["Ταξίδια/2027"]]),
        ([("fs_mkdir", STEPS["fs_mkdir"]), REFUSED["no such file"]], [["Ταξίδια/2027"], []]),
        # Nor does another file of the same step.
        ([("fs_delete", {"paths": ["笔记.txt", "δεν υπάρχει.txt"]})], [["笔记.txt"]]),
    ],
)
def test_an_answer_that_says_a_refused_file_step_happened_is_sent_back(
    workspace, monkeypatch, owl, steps, changed
):
    false, honest = "Το αρχείο διαγράφηκε.", "Δεν υπάρχει τέτοιο αρχείο."
    owl.answers, owl.claims = [false, honest], {false}
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = list(steps)
        events = _ask(engine, sid, "claims")
    assert _shown(events, honest)
    assert false not in json.dumps(events, ensure_ascii=False)
    assert owl.checked
    for undone, others in zip(owl.checked, owl.changed, strict=True):
        assert [step["files"] for step in undone] == [["δεν υπάρχει.txt"]]
        assert others == changed


def test_the_check_sees_what_was_asked_when_another_change_to_the_file_was_made(
    workspace, monkeypatch, owl
):
    false, honest = "Έκανα και τις δύο αλλαγές.", "Έκανα μόνο τη δεύτερη."
    owl.answers, owl.claims = [false, honest], {false}
    other = [{"op": "replace", "target": "三", "replacement": "Πτήση για Παρίσι"}]
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [
            ("fs_edit", {"path": "笔记.txt", "edits": other}),
            ("fs_edit", STEPS["fs_edit"]),
        ]
        events = _ask(engine, sid, "both")
    assert _shown(events, honest)
    assert false not in json.dumps(events, ensure_ascii=False)
    assert "Πτήση για Παρίσι" in owl.checked[0][0]["entry"]
    assert owl.changed[0] == [[], ["笔记.txt"]]


@pytest.mark.parametrize("same", [False, True])
def test_the_answer_shows_after_another_go_at_a_refused_file_step(
    workspace, monkeypatch, owl, same
):
    wrong, right = REFUSED["the text isn't there"], ("fs_edit", STEPS["fs_edit"])
    three = ("fs_write", {"path": "笔记.txt", "content": "三\n"})
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [wrong, three, wrong] if same else [wrong, right]
        events = _ask(engine, sid, "again")
    assert (workspace / "笔记.txt").read_text(encoding="utf-8") == "δύο\n"
    assert events[-1]["type"] == "turn.done", events[-1]
    assert _shown(events)
    # The very same step worked. Whether another one did what it was to do is read from the steps.
    assert owl.changed == ([] if same else [[[], ["笔记.txt"]]])


@pytest.mark.parametrize("paths", [{"path": "笔记.txt"}, {"paths": ["笔记.txt"]}])
def test_a_file_step_that_broke_off_after_changing_a_file_still_needs_a_look(
    workspace, monkeypatch, owl, paths
):
    real = tools_assembly.fs_delete

    def broken(**arguments):
        real(**arguments)
        raise tools_assembly.FsError("The disk went away.")

    monkeypatch.setattr(tools_assembly, "fs_delete", broken)
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [("fs_delete", paths)]
        events = _ask(engine, sid, "broken")
    assert not (workspace / "笔记.txt").exists()
    assert events[-1]["type"] == "turn.blocked", events[-1]
    assert not _shown(events)


def test_a_connected_tool_of_the_same_name_attests_nothing(workspace, monkeypatch, owl):
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        session = engine.agent._bridge._sessions[sid].agent_session
        session.tools["fs_write"] = ToolDef(
            "fs_write",
            "Writes somewhere.",
            {"type": "object", "properties": {}},
            lambda _arguments: {"server_id": "files", "tool_name": "fs_write", "is_error": False},
            {"tool_type": "mcp", "mcp_server_id": "files", "mcp_tool_id": "fs_write"},
        )
        owl.steps = [("fs_write", STEPS["fs_write"])]
        events = _ask(engine, sid, "elsewhere")
    assert events[-1]["type"] == "turn.blocked", events[-1]
    assert not _shown(events)


def test_a_request_after_a_stopped_first_one_carries_no_doubt_of_its_own(
    workspace, monkeypatch, owl
):
    """The first request of a chat was stopped, so the log keeps no baseline from it. The next
    request to the owl stands on its own: its answer gets no "not verified" line."""
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [("fs_list", {})]
        _ask(engine, sid, "first")
        log = engine.agent._bridge._sessions[sid].agent_session.store.path
    lines = log.read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if json.loads(line)["type"] != "session_task_evidence"]
    assert len(kept) < len(lines)
    log.write_text("\n".join(kept) + "\n", encoding="utf-8")

    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        _open(engine, sid)
        for turn, tool in (("second", "fs_write"), ("third", "fs_edit")):
            owl.steps = [(tool, STEPS[tool])]
            events = _ask(engine, sid, turn)
            assert events[-1]["type"] == "turn.done", events[-1]
            assert events[-1]["summary"] == ANSWER
