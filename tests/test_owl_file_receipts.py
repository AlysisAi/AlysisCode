"""An owl's own file steps: the Engine makes the change itself, so it says what became of it.

Real ACP, session and file tools. Only the model is simulated.
"""

from __future__ import annotations

import json
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest

from alysis_code.agent import tools_assembly
from alysis_code.agent.owl_outcome_check import (
    OUTCOME_CHECK_INSTRUCTIONS,
    RESULT_CHECK_INSTRUCTIONS,
)
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent.turn import core
from alysis_code.llm.types import LLMResponse, ToolCall
from alysis_code.person_request import FILE_CHANGE_TOOLS, permitted_by_request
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
        self.announced: set[str] = set()
        self.checked: list[list[dict]] = []
        self.changed: list[list[list[str]]] = []
        self.serial = 0

    def chat(self, *, messages, **_kwargs):
        if messages[0]["content"] == OUTCOME_CHECK_INSTRUCTIONS:
            evidence = json.loads(messages[1]["content"])
            self.checked.append(evidence["steps"])
            self.changed.append([step.get("changed") for step in evidence["file_steps"]])
            claims = evidence["draft_reply"] in self.claims
            announces = evidence["draft_reply"] in self.announced
            verdict = [
                {
                    "id": step["id"],
                    "claims_done": claims,
                    "announces": announces,
                    "sentence": evidence["draft_reply"] if announces else None,
                }
                for step in evidence["steps"]
            ]
            return LLMResponse(content=json.dumps({"steps": verdict}), tool_calls=[], raw={})
        if messages[0]["content"] == RESULT_CHECK_INSTRUCTIONS:
            claims = json.loads(messages[1]["content"])["reply"] in self.claims
            verdict = json.dumps({"claims_result": claims})
            return LLMResponse(content=verdict, tool_calls=[], raw={})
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
    prompt = _owl_prompt(sid, turn, "Τακτοποίησε τα.")
    prompt["_meta"]["alysis"]["personRequest"] = {
        "owlHostActions": ["agents"],
        "ownComputer": {"agents": ["attach_file"]},
    }
    request = engine.request("session/prompt", prompt)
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
    # What the tool answered is something the owl saw. It vouches for no file of the person's.
    assert events[-1]["type"] == "turn.done", events[-1]
    assert [proof["kind"] for proof in events[-1]["proof"]] == ["observedRead"]
    assert not (workspace / STEPS["fs_write"]["path"]).exists()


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


CANT_MAKE = "make_owl_file", {"name": "ταξίδι.sketch", "summary": "Σχέδιο", "text": "α"}
CALENDAR = (
    "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//x//y//EL\r\nBEGIN:VEVENT\r\nUID:1\r\n"
    "DTSTAMP:20270101T000000Z\r\nDTSTART:20270112T130000Z\r\nSUMMARY:Συνάντηση\r\n"
    "END:VEVENT\r\nEND:VCALENDAR\r\n"
)


@pytest.mark.parametrize(
    "after",
    [[], [("fs_write", {"path": "ταξίδι.txt", "content": "α\n"})]],
    ids=["nothing else", "a file in its folder"],
)
def test_an_answer_that_says_a_file_couldnt_be_made_is_shown(workspace, monkeypatch, owl, after):
    # The person's file was refused before anything was saved, and the owl says so.
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [CANT_MAKE, *after]
        events = _ask(engine, sid, "make")
    assert events[-1]["type"] == "turn.done", events[-1]
    assert events[-1]["summary"] == ANSWER
    assert _shown(events)
    assert [step["tool"] for step in owl.checked[0]] == ["make_owl_file"]


def test_an_answer_that_claims_a_file_that_wasnt_made_is_not_shown(workspace, monkeypatch, owl):
    honest = "Δεν μπόρεσα να φτιάξω αυτό το αρχείο."
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [CANT_MAKE]
        owl.claims = {ANSWER}
        owl.answers = [ANSWER, honest]
        events = _ask(engine, sid, "corrected")
        owl.steps = [CANT_MAKE]
        owl.answers = []
        still = _ask(engine, sid, "still")
    assert events[-1]["type"] == "turn.done", events[-1]
    assert _shown(events, honest) and not _shown(events)
    assert still[-1]["type"] in {"turn.failed", "turn.blocked"}
    assert not _shown([event for event in still if event not in events])


def test_a_file_made_beside_one_that_couldnt_be_keeps_the_answer(workspace, monkeypatch, owl):
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [
            CANT_MAKE,
            ("make_owl_file", {"name": "会议.ics", "summary": "Συνάντηση", "text": CALENDAR}),
        ]
        events = _ask(engine, sid, "both")
    made = [event for event in events if event["type"] == "artifact.created"]
    assert [event["name"] for event in made] == ["会议.ics"]
    assert events[-1]["type"] == "turn.done", events[-1]
    assert events[-1]["summary"] == ANSWER
    # The check sees that the second file was saved.
    assert owl.changed == [[[], ["会议.ics"]]]


@pytest.mark.parametrize("reads_on", [True, False], ids=["reads on", "needs only this part"])
def test_a_translation_of_half_a_contract_is_not_handed_over_as_the_whole(
    workspace, monkeypatch, owl, reads_on
):
    contract = "\n".join(
        f"§ {number} " + "Die Kaution beträgt 850 €. " * 20 for number in range(400)
    )
    (workspace / "Vertrag.txt").write_text(contract, encoding="utf-8")
    read = ("document_operation", {"action": "read", "source": "Vertrag.txt"})
    file = {"name": "合同.docx", "summary": "合同", "text": "押金为850欧元。" * 1_400}
    half = ("make_owl_file", file)
    if reads_on:
        # From one place to the last: the model reads each part, however long they are.
        rest = [(read[0], {**read[1], "offset": at}) for at in (48_000, len(contract) - 1_000)]
        rest.append((half[0], {**file, "text": file["text"] * 2}))
    else:
        rest = [(half[0], {**file, "summary": "合同，仅前半部分"})]
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [read, half, *rest]
        events = _ask(engine, sid, "translate")
    made = [event for event in events if event["type"] == "artifact.created"]
    assert [event["name"] for event in made] == ["合同.docx"]
    assert events[-1]["type"] == "turn.done", events[-1]
    assert not [event for event in events if event["type"] == "approval.requested"]


def test_a_check_that_fails_after_a_file_was_made_hides_neither_file_nor_answer(
    workspace, monkeypatch, owl
):
    # The owl's files live outside its folder, where the document check can't open them.
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [
            ("make_owl_file", {"name": "λίστα.docx", "summary": "Λίστα", "text": "# Λίστα\n\nα"}),
            ("artifact_check", {"path": "λίστα.docx"}),
            ("artifact_check", {"path": "outputs/λίστα.docx"}),
        ]
        events = _ask(engine, sid, "checked")
    assert [e["name"] for e in events if e["type"] == "artifact.created"] == ["λίστα.docx"]
    assert [e["ok"] for e in events if e["type"] == "step.finished"] == [True, False, False]
    assert events[-1]["type"] == "turn.done", events[-1]
    assert events[-1]["summary"] == ANSWER


SHEET = {"name": "Umsatz", "rows": [["Monat", "Umsatz"], ["Jän", 1234.5], ["März", "=B2"]]}
CANT_FORMAT = (
    "make_owl_file",
    {"name": "Umsätze.xlsx", "summary": "Tabelle", "sheets": [{**SHEET, "formats": {"B2": "0"}}]},
)
ANOTHER_WAY = [
    ("fs_write", {"path": "spec.json", "content": json.dumps({"sheets": [SHEET]})}),
    (
        "document_operation",
        {"action": "create", "format": "xlsx", "spec": "spec.json", "output": "Umsätze.xlsx"},
    ),
]


def _attaches(engine, sid, attached=None):
    def attach(arguments):
        if attached is not None:
            # Otherwise the person would be asked whether they may see their own file.
            assert permitted_by_request("agents", "attach_file", False)
            attached.append(arguments["path"])
        return {
            "server_id": "agents",
            "tool_name": "attach_file",
            "content": [{"type": "text", "text": "Attached."}],
            "structured_content": {"owlHostAction": {"kind": "ownStep"}},
        }

    name = "mcp__agents__attach_file"
    metadata = {"tool_type": "mcp", "mcp_server_id": "agents", "host_mcp_tool": "attach_file"}
    tool = ToolDef(name, name, {"type": "object"}, attach, metadata=metadata)
    engine.agent._owl_activity.engine_sessions[sid].tools[name] = tool
    return name


@pytest.mark.parametrize("named", [True, False], ids=["name", "path"])
def test_a_file_made_another_way_and_attached_is_not_missing(workspace, monkeypatch, owl, named):
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        _ask(engine, sid, "hello")
        attach = _attaches(engine, sid)
        shown = {
            "path": str(workspace / "Umsätze.xlsx"),
            **({"name": "Umsätze.xlsx"} if named else {}),
        }
        owl.steps = [CANT_FORMAT, *ANOTHER_WAY, (attach, shown)]
        # A model that would still call the finished file missing is not asked.
        owl.claims = {ANSWER}
        events = _ask(engine, sid, "made")
    assert (workspace / "Umsätze.xlsx").is_file()
    assert owl.checked == []
    assert events[-1]["type"] == "turn.done", events[-1]
    assert events[-1]["summary"] == ANSWER


def test_the_check_sees_what_made_a_file_after_the_failed_try(workspace, monkeypatch, owl):
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        owl.steps = [CANT_FORMAT, *ANOTHER_WAY]
        events = _ask(engine, sid, "made")
    assert events[-1]["type"] == "turn.done", events[-1]
    assert owl.changed == [[[], ["spec.json"], ["Umsätze.xlsx"]]]


@pytest.mark.parametrize("again", [True, False])
def test_an_answer_that_only_announces_the_failed_step_is_not_the_last_word(
    workspace, monkeypatch, owl, again
):
    """Nothing runs after an owl's answer, so "I'll do it again" has to be done before it."""
    promise = "我会改好参数再试一次。"
    owl.announced = {promise}
    owl.answers = [promise] * 3
    owl.steps = [REFUSED["the text isn't there"]]
    told = []
    chat = owl.chat

    def reading(*, messages, **kwargs):
        feedback = [str(m["content"]) for m in messages if "it announces work" in str(m["content"])]
        if feedback and not told:
            told.extend(feedback)
            if again:
                owl.steps, owl.answers = [("fs_edit", STEPS["fs_edit"])], []
        return chat(messages=messages, **kwargs)

    monkeypatch.setattr(owl, "chat", reading)
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        events = _ask(engine, _open(engine), "change")
    assert told and promise in told[0]
    assert (workspace / "笔记.txt").read_text(encoding="utf-8") == ("δύο\n" if again else "one\n")
    assert events[-1]["type"] == "turn.done"
    assert _shown(events, ANSWER if again else promise)
    assert _shown(events, promise) is not again


def _told(owl, monkeypatch, then=None):
    """The notes about files that aren't in the chat, and what the owl does once it reads one."""
    told: list[str] = []
    chat = owl.chat

    def reading(*, messages, **kwargs):
        notes = [str(m["content"]) for m in messages if "can't open" in str(m["content"])]
        if len(notes) > len(told):
            told[:] = notes
            if then is not None:
                owl.steps, owl.answers = [then], []
        return chat(messages=messages, **kwargs)

    monkeypatch.setattr(owl, "chat", reading)
    return told


@pytest.mark.parametrize("case", ["host-can", "owl-does", "nobody-does"])
def test_a_file_the_answer_names_is_put_in_the_chat(workspace, monkeypatch, owl, case):
    """The person can't open the owl's working folder: "saved as X" gives them nothing. Asked to
    attach it, an owl answers about the attaching and what it had found out is lost."""
    attached: list[str] = []
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        _ask(engine, sid, "hello")
        attach = _attaches(engine, sid, attached)
        if case != "host-can":
            monkeypatch.setattr(core, "attach_finished_files", lambda *_args: [])
        told = _told(
            owl, monkeypatch, (attach, {"path": "Umsätze.xlsx"}) if case == "owl-does" else None
        )
        said = "Zusammen 327,80 €. Gespeichert als `Umsätze.xlsx`."
        owl.steps, owl.answers = [*ANOTHER_WAY], [said, said]
        events = _ask(engine, sid, "made")
    assert len(told) == (case != "host-can")
    assert not told or ("Umsätze.xlsx" in told[0] and "spec.json" not in told[0])
    assert [Path(path).name for path in attached] == (
        [] if case == "nobody-does" else ["Umsätze.xlsx"]
    )
    assert events[-1]["type"] == "turn.done", events[-1]
    assert events[-1]["summary"] == (ANSWER if case == "owl-does" else said)


@pytest.mark.parametrize("case", ["attached", "changed-after", "not-named", "older-file"])
def test_only_a_file_made_this_turn_and_missing_from_the_chat_is_put_there(
    workspace, monkeypatch, owl, case
):
    (workspace / "παλιό.txt").write_text("παλιό\n", encoding="utf-8")
    write = ("fs_write", {"path": "νέο.txt", "content": "ένα\n"})
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        _ask(engine, sid, "hello")
        attached: list[str] = []
        attach = (_attaches(engine, sid, attached), {"path": str(workspace / "νέο.txt")})
        told = _told(owl, monkeypatch)
        again = {"op": "replace", "target": "ένα", "replacement": "δύο"}
        owl.steps = {
            "attached": [write, attach],
            "changed-after": [write, attach, ("fs_edit", {"path": "νέο.txt", "edits": [again]})],
            "not-named": [write],
            "older-file": [write],
        }[case]
        said = {"not-named": "Έτοιμο.", "older-file": "Το παλιό.txt έμεινε όπως ήταν."}
        owl.answers = [said.get(case, "Έτοιμο: νέο.txt.")]
        events = _ask(engine, sid, "made")
    assert not told
    assert len(attached) == {"attached": 1, "changed-after": 2}.get(case, 0)
    assert events[-1]["type"] == "turn.done", events[-1]


@pytest.mark.parametrize("case", ["one", "own", "two", "given", "one-of-two-named"])
def test_the_file_a_short_answer_is_about_is_in_the_chat(workspace, monkeypatch, owl, case):
    """ "Done" names no file, and the person's changed list stood where nobody looks."""
    own = workspace / ".alysis_files" / "aa" / "Preise.csv"
    own.parent.mkdir(parents=True)
    own.write_text("Brot;1\n", encoding="utf-8")
    where = own.relative_to(workspace).as_posix()
    change = [{"op": "replace", "target": "Brot", "replacement": "Käse"}]
    second = [ANOTHER_WAY[0], ("document_operation", {**ANOTHER_WAY[1][1], "output": "Zwei.xlsx"})]
    given = {"name": "λίστα.docx", "summary": "Λίστα", "text": "# Λίστα\n\nα"}
    attached: list[str] = []
    with closing(_Engine(workspace, monkeypatch, owl)) as engine:
        sid = _open(engine)
        _ask(engine, sid, "hello")
        _attaches(engine, sid, attached)
        told = _told(owl, monkeypatch)
        owl.steps = {
            "one": [*ANOTHER_WAY],
            "own": [
                ("fs_read", {"path": where}),
                ("fs_edit", {"path": where, "edits": change}),
                *ANOTHER_WAY,
            ],
            "two": [*ANOTHER_WAY, *second],
            "given": [*ANOTHER_WAY, ("make_owl_file", given)],
            "one-of-two-named": [*ANOTHER_WAY, *second],
        }[case]
        owl.answers = ["Fertig: Zwei.xlsx." if case == "one-of-two-named" else "Fertig."]
        events = _ask(engine, sid, "made")
    assert [Path(path).name for path in attached] == {
        "one": ["Umsätze.xlsx"],
        "own": ["Preise.csv"],
        "one-of-two-named": ["Zwei.xlsx"],
    }.get(case, [])
    assert not told
    assert events[-1]["type"] == "turn.done", events[-1]
