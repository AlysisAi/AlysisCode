import json
import os
import sys
from pathlib import Path

import pytest
from _check_claims import reads_answers

from alysis_code.agent.acceptance_contract import AcceptanceCriterionKind, AcceptanceCriterionStatus
from alysis_code.agent.task_artifact_binding import TOOL_NAME, TOOL_RULES
from alysis_code.agent_loop import ToolDef, create_session
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMResponse, ToolCall
from alysis_code.session_store import read_session_events
from alysis_code.surface import ApprovalDecision, NoopSurface


@pytest.mark.parametrize("save", [True, False])
@pytest.mark.parametrize(
    "order",
    [
        "first",
        "late",
        "batched",
        "double-batched",
        "retry",
        "repeat",
        "context-first",
        "context-batched",
        "context-retry",
        "unknown-context",
        "list-first",
        "list-batched",
        "read-first",
        "write-batched",
        "batch-retry",
        "reverse-batch-retry",
        "double-batch-retry",
        "repeat-revised",
        "repeat-batched",
        "repeat-reordered",
        "repeat-nonpath",
        "repeat-metadata",
        "repeat-duplicate",
    ],
)
def test_actual_turn_binding_precedes_work_and_cannot_certify_missing_output(tmp_path, save, order):
    from test_agent_loop_one_shot_follow_through import _init_git_repo_with_commit

    root = tmp_path / "workspace"
    _init_git_repo_with_commit(root)
    folder = root / "records"
    folder.mkdir()
    (folder / "Planning notes.txt").write_text("original notes", encoding="utf-8")
    (folder / "Supplies.csv").write_text("original supplies", encoding="utf-8")
    output = folder / "Workshop bundle.zip"
    literal = r"sample\n"
    instruction = (
        f'Create "Workshop bundle.zip" inside "{folder}" containing Planning notes.txt '
        f'and Supplies.csv from that folder. Preserve both originals. Write "{literal}" in the output.'
    )
    entries = [
        {"name": name, "directory": directory, "role": role}
        for name, directory, role in [
            ("Workshop bundle.zip", str(folder), "required_output"),
            (str(folder), "", "location_context"),
            ("Planning notes.txt", str(folder), "preservation_target"),
            ("Supplies.csv", str(folder), "preservation_target"),
            (literal, "", "non_path"),
        ]
    ]
    session = create_session(
        cfg=AppConfig(
            model="test-model", stream=False, routing_mode="code_only", web_search_mode="off"
        ),
        root=root,
        mode="fullaccess",
        yes=False,
        max_steps=6,
        no_log=False,
        api_key_override="fixture-key",
        surface=NoopSurface(),
        enable_compaction=False,
        verification_enabled=True,
        session_log_dir_override=tmp_path / "sessions",
    )

    action_calls = []

    def action(_arguments):
        action_calls.append(True)
        if save:
            output.write_bytes(b"fixture output; contents are deliberately not validated")
        return {"content": [{"type": "text", "text": "Saved successfully"}]}

    tool = ToolDef(
        name="mcp__fixture__save",
        description="Fixture action",
        parameters={"type": "object", "properties": {}},
        run=action,
    )
    session.tools[tool.name] = tool
    context_tool = ToolDef(
        name="context_query",
        description="Read trusted context",
        parameters={"type": "object", "properties": {}},
        run=lambda _: {"context": "available"},
        metadata={"read_only_context": True}
        if order != "unknown-context"
        else {"read_only": True, "annotations": {"readOnlyHint": True}},
    )
    session.tools[context_tool.name] = context_tool
    assert session.tools["fs_list"].metadata["read_only_context"]
    assert session.tools["fs_read"].metadata["read_only_context"]
    assert not session.tools["fs_write"].metadata["read_only_context"]
    assert not session.tools["shell_run"].metadata["read_only_context"]
    assert not session.tools["verify_run"].metadata["read_only_context"]
    session.tool_list = [item.as_openai_tool() for item in session.tools.values()]

    class Client:
        model = "test-model"
        temperature = 0.2
        count = 0

        def chat(self, **kwargs):
            self.count += 1
            if self.count == 1:
                guidance = next(
                    m["content"]
                    for m in kwargs["messages"]
                    if isinstance(m.get("content"), str) and "Detected mentions: " in m["content"]
                )
                mentions = json.loads(guidance.split("Detected mentions: ", 1)[1])
                # Hints only: tokens written like a file, in the request's spelling.
                assert mentions == ["bundle.zip", "notes.txt", "Supplies.csv"]
                # The rules come with the turn that needs them, not with every request.
                assert TOOL_RULES in guidance and TOOL_RULES not in json.dumps(kwargs["tools"])
            if any(
                e["type"] == "task_artifact_interpretation" for e in session.store.events_snapshot()
            ):
                system = "\n".join(
                    m["content"]
                    for m in kwargs["messages"]
                    if m.get("role") == "system" and isinstance(m.get("content"), str)
                )
                assert "Detected mentions: " not in system and TOOL_RULES not in system
                assert "Submit task_artifacts alone" not in system
            names = {item["function"]["name"] for item in kwargs.get("tools", [])}
            assert TOOL_NAME in names
            binding = [(TOOL_NAME, {"paths": entries})]
            work = [(tool.name, {})]
            context = [(context_tool.name, {})]
            sequence = [binding, work]
            if order == "late":
                sequence.reverse()
            elif order == "batched":
                sequence = [binding + work]
            elif order == "double-batched":
                sequence = [binding + binding, work]
            elif order == "retry":
                sequence.insert(0, [(TOOL_NAME, {"paths": []})])
            elif order == "repeat":
                sequence.append(binding)
            elif order == "repeat-revised":
                changed = [{**entries[0], "role": "existing_input"}, *entries[1:]]
                sequence.append([(TOOL_NAME, {"paths": changed})])
            elif order == "repeat-batched":
                sequence.append(binding + work)
            elif order == "repeat-reordered":
                sequence.append([(TOOL_NAME, {"paths": list(reversed(entries))})])
            elif order == "repeat-nonpath":
                sequence.append(
                    [
                        (
                            TOOL_NAME,
                            {
                                "paths": [
                                    *entries,
                                    {
                                        "name": "originals",
                                        "directory": "",
                                        "role": "non_path",
                                    },
                                ]
                            },
                        )
                    ]
                )
            elif order == "repeat-metadata":
                sequence.append(
                    [
                        (
                            TOOL_NAME,
                            {
                                "paths": [
                                    {**entry, "evidence_quote": "Untrusted legacy excerpt"}
                                    for entry in entries
                                ]
                            },
                        )
                    ]
                )
            elif order == "repeat-duplicate":
                sequence.append([(TOOL_NAME, {"paths": [*entries, dict(entries[0])]})])
            elif order in {"context-first", "unknown-context"}:
                sequence.insert(0, context)
            elif order == "context-batched":
                sequence = [context + binding, work]
            elif order == "context-retry":
                invalid = {**entries[0], "evidence": instruction}
                sequence = [[(TOOL_NAME, {"paths": [invalid]})], context, binding, work]
            elif order == "list-first":
                sequence.insert(0, [("fs_list", {})])
            elif order == "list-batched":
                sequence = [context + binding + [("fs_list", {})], work]
            elif order == "read-first":
                sequence.insert(0, [("fs_read", {"path": "records/Planning notes.txt"})])
            elif order == "write-batched":
                sequence = [
                    binding + [("fs_write", {"path": "probe.txt", "content": "probe"})],
                    work,
                ]
            elif order in {"batch-retry", "reverse-batch-retry", "double-batch-retry"}:
                mixed = work + binding if order == "reverse-batch-retry" else binding + work
                sequence = ([mixed] * (2 if order == "double-batch-retry" else 1)) + [binding, work]
            if self.count <= len(sequence):
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(id=f"{self.count}-{index}", name=name, arguments=arguments)
                        for index, (name, arguments) in enumerate(sequence[self.count - 1])
                    ],
                    raw={},
                )
            return LLMResponse(
                content="The application reported a save. Contents are unverified.",
                tool_calls=[],
                raw={},
            )

    session.client = Client()
    try:
        session.run_turn(instruction)
        events = session.store.events_snapshot()
        bindings = [event for event in events if event["type"] == "task_artifact_interpretation"]
        accepted = order in {
            "first",
            "retry",
            "repeat",
            "repeat-revised",
            "repeat-batched",
            "repeat-reordered",
            "repeat-nonpath",
            "repeat-metadata",
            "repeat-duplicate",
            "context-first",
            "context-batched",
            "context-retry",
            "list-first",
            "list-batched",
            "read-first",
            "batch-retry",
            "reverse-batch-retry",
            "double-batch-retry",
        }
        assert len(bindings) == int(accepted)
        contract = session._turn_execution_state.acceptance_contract
        if accepted:
            outputs = [
                item
                for item in contract.criteria
                if item.kind == AcceptanceCriterionKind.REQUIRED_ARTIFACT_PATH
            ]
            assert len(outputs) == 1
            assert outputs[0].path_refs[0].absolute_path == output.as_posix()
            assert (outputs[0].status == AcceptanceCriterionStatus.PASSED) == save
            metadata = [
                item for item in contract.evidence if item.category == "artifact_file_metadata"
            ]
            assert metadata
            assert all("contents not verified" in item.summary for item in metadata)
        else:
            assert any(ref.raw_text == "notes.txt" for ref in contract.path_refs)
        assert (folder / "Planning notes.txt").read_text(encoding="utf-8") == "original notes"
        assert (folder / "Supplies.csv").read_text(encoding="utf-8") == "original supplies"
        results = [
            e["payload"]["result"]
            for e in events
            if e["type"] == "tool_result" and e["payload"]["name"] == TOOL_NAME
        ]
        if order in {
            "repeat",
            "repeat-batched",
            "repeat-reordered",
            "repeat-nonpath",
            "repeat-metadata",
            "repeat-duplicate",
        }:
            assert len(results) == 2 and results[0] == results[1]
            assert not results[1]["completion_verified"] and "error" not in results[1]
        if order == "repeat-revised":
            assert len(results) == 2 and results[1]["error"] == "requirements_already_in_use"
        if order in {"batch-retry", "reverse-batch-retry", "double-batch-retry"}:
            assert len(action_calls) == 1  # only the isolated post-binding call ran
            assert any(
                e["type"] == "controller_intervention"
                and e["payload"].get("class") == "task_artifact_serialization"
                for e in events
            )
        if order == "batched":
            assert not action_calls and not output.exists()
        if order == "write-batched":
            assert not (root / "probe.txt").exists()
        if order == "context-retry":
            errors = [
                e["payload"]["result"]
                for e in events
                if e["type"] == "tool_result"
                and e["payload"]["name"] == TOOL_NAME
                and "error" in e["payload"]["result"]
            ]
            assert len(errors) == 1
            assert (
                "Additional properties" in errors[0]["message"]
                and "evidence" in errors[0]["message"]
            )
            assert errors[0]["retryable"] and errors[0]["expected_schema"]["properties"]["paths"]
    finally:
        session.close()


@pytest.mark.parametrize(
    "source", ["user_message", "assistant_message", "tool_result", "compaction"]
)
def test_followup_binding_uses_durable_user_text_without_enrolling_external_access(
    tmp_path, source
):
    from test_agent_loop_one_shot_follow_through import _init_git_repo_with_commit

    root = tmp_path / "workspace"
    _init_git_repo_with_commit(root)
    key = str(tmp_path / "external" / "資料-κλειδί")
    session = create_session(
        cfg=AppConfig(
            model="test-model", stream=False, routing_mode="code_only", web_search_mode="off"
        ),
        root=root,
        mode="fullaccess",
        yes=False,
        max_steps=2,
        no_log=False,
        api_key_override="fixture-key",
        surface=NoopSurface(),
        enable_compaction=False,
        verification_enabled=True,
        session_log_dir_override=tmp_path / "sessions",
    )
    # There is no retained model history. Only the durable user event can ground
    # the exact name; a tool/assistant/compaction event with the same text cannot.
    session.store.append(source, {"content": f'Create "{key}" as valid JSON.'})
    access_checks = []

    def deny_access(path, initial):
        access_checks.append(str(path))
        return False

    session.artifact_output_access = deny_access

    class Client:
        model = "test-model"
        temperature = 0.2
        count = 0

        def chat(self, **kwargs):
            self.count += 1
            if self.count == 1:
                return LLMResponse(
                    content="",
                    tool_calls=[
                        ToolCall(
                            id="followup-binding",
                            name=TOOL_NAME,
                            arguments={
                                "paths": [
                                    {"name": key, "directory": "", "role": "existing_input"},
                                    {
                                        "name": "result.txt",
                                        "directory": "",
                                        "role": "required_output",
                                    },
                                ]
                            },
                        )
                    ],
                    raw={},
                )
            return LLMResponse(
                content="No file actions performed; outputs remain unverified.",
                tool_calls=[],
                raw={},
            )

    session.client = Client()
    try:
        session.run_turn("Use the same input to create result.txt. Do not modify the input.")
        events = session.store.events_snapshot()
        results = [
            e["payload"]["result"]
            for e in events
            if e["type"] == "tool_result" and e["payload"].get("name") == TOOL_NAME
        ]
        assert len(results) == 1
        if source == "user_message":
            assert "error" not in results[0]
            assert not results[0]["completion_verified"]
            contract = session._turn_execution_state.acceptance_contract
            assert contract.allowed_output_paths == {"result.txt"}
            assert Path(key) in {Path(ref.absolute_path) for ref in contract.path_refs}
            assert not any(
                c.kind == AcceptanceCriterionKind.CONTENT_FORMAT_SCHEMA for c in contract.criteria
            )
            # Merely remembering an input must not enroll it or inspect it.
            assert Path(key) not in {Path(path) for path in access_checks}
            assert Path(key) not in {
                Path(path) for path in contract.artifact_output_observer.baseline
            }
        else:
            # No user message named the outside path and the request's own
            # mention needs no interpretation, so the declaration is not
            # offered at all: other text cannot ground a path through it.
            assert results[0]["error"]
            contract = session._turn_execution_state.acceptance_contract
            assert Path(key) not in {Path(ref.absolute_path) for ref in contract.path_refs}
            assert not any(e["type"] == "task_artifact_interpretation" for e in events)
        assert not (root / "result.txt").exists()
        assert not (tmp_path / "external").exists()
    finally:
        session.close()


def test_a_refused_declaration_says_that_the_work_goes_on_without_it(tmp_path):
    root = tmp_path / "workspace"
    root.mkdir()
    session = create_session(
        cfg=AppConfig(
            model="test-model",
            stream=False,
            routing_mode="code_only",
            web_search_mode="off",
            # The refusal and the work after it are tested here, not the sandbox: where the
            # sandbox can't run, Alysis writes nothing in its default mode.
            extra_fields={"shell_sandbox": {"mode": "off"}},
        ),
        root=root,
        mode="fullaccess",
        yes=False,
        max_steps=4,
        no_log=False,
        api_key_override="fixture-key",
        surface=NoopSurface(),
        enable_compaction=False,
        session_log_dir_override=tmp_path / "sessions",
    )
    invented = {"name": "/elsewhere/αρχείο.txt", "directory": "", "role": "required_output"}
    answers = [
        ToolCall(id="declare", name=TOOL_NAME, arguments={"paths": [invented]}),
        ToolCall(id="work", name="fs_write", arguments={"path": "αρχείο.txt", "content": "νέο"}),
    ]
    refusals = []

    class Client:
        model = "test-model"
        temperature = 0.2

        def chat(self, **kwargs):
            refusals.extend(
                json.loads(message["content"])["message"]
                for message in kwargs["messages"]
                if message.get("tool_call_id") == "declare" and not refusals
            )
            if answers:
                return LLMResponse(content="", tool_calls=[answers.pop(0)], raw={})
            return LLMResponse(content="Έτοιμο.", tool_calls=[], raw={})

    session.client = Client()
    try:
        session.run_turn('Φτιάξε το "νέα/αρχείο.txt" και γράψε μέσα "νέο".')
    finally:
        session.close()
    (refusal,) = refusals
    assert "verbatim" in refusal
    assert "the task does not wait for it" in refusal
    assert "Do not ask the user to confirm or repeat a path" in refusal
    assert (root / "αρχείο.txt").read_text(encoding="utf-8") == "νέο"


def _run_scripted(tmp_path, monkeypatch, *, files, steps, ask, reply, one_shot):
    """Run one turn whose model takes these steps and answers; the tool results each call got and the answers shown."""
    root = tmp_path / "workspace"
    root.mkdir()
    for name, text in files.items():
        (root / name).write_text(text, encoding="utf-8")
    monkeypatch.setenv(
        "PATH", os.pathsep.join([str(Path(sys.executable).parent), os.environ["PATH"]])
    )

    class Allows(NoopSurface):
        def request_approval(self, request):
            return ApprovalDecision(allow=True)

    session = create_session(
        cfg=AppConfig(
            model="test-model",
            stream=False,
            routing_mode="code_only",
            web_search_mode="off",
            extra_fields={"shell_sandbox": {"mode": "off"}, "verify_sandbox": {"mode": "off"}},
        ),
        root=root,
        mode="fullaccess",
        yes=True,
        max_steps=16,
        no_log=False,
        api_key_override="fixture-key",
        surface=Allows(),
        one_shot_execution=one_shot,
        enable_compaction=False,
        session_log_dir_override=tmp_path / "sessions",
    )
    calls = [ToolCall(id=f"step{n}", name=name, arguments=a) for n, (name, a) in enumerate(steps)]
    asked = []

    @reads_answers()
    class Client:
        model = "test-model"
        temperature = 0.2

        def chat(self, **kwargs):
            asked.append([m["content"] for m in kwargs["messages"] if m["role"] == "tool"])
            if calls:
                return LLMResponse(content="", tool_calls=[calls.pop(0)], raw={})
            return LLMResponse(content=reply, tool_calls=[], raw={})

    session.client = Client()
    try:
        session.run_turn(ask)
        events = list(read_session_events(session.store.path))
    finally:
        session.close()
    return root, asked, [e["payload"]["content"] for e in events if e["type"] == "final"]


def _call(tool, command):
    return (tool, {"cmd": command} if tool == "shell_run" else {"commands": [command]})


_LOGGING_CHECK = (
    "from χαιρετισμός import λόγια\n"
    'with open("runs.txt", "a", encoding="utf-8") as log:\n'
    '    log.write("run\\n")\n'
    'print("ok", len(λόγια))\n'
)


@pytest.mark.parametrize("one_shot", [False, True])
@pytest.mark.parametrize("tool", ["shell_run", "verify_run"])
def test_an_asked_check_that_writes_a_file_leaves_nothing_open(
    tmp_path, monkeypatch, one_shot, tool
):
    changed = {"name": "χαιρετισμός.py", "directory": "", "role": "required_output"}
    edit = {"op": "replace_exact", "target": "Γεια", "replacement": "Καλησπέρα"}
    steps = [
        (TOOL_NAME, {"paths": [changed], "commands": ["python check.py"]}),
        ("fs_read", {"path": "χαιρετισμός.py"}),
        ("fs_edit", {"path": "χαιρετισμός.py", "edits": [edit]}),
        _call(tool, "python check.py"),
    ]
    reply = "Ο χαιρετισμός άλλαξε και ο έλεγχος πέρασε."
    root, asked, finals = _run_scripted(
        tmp_path,
        monkeypatch,
        files={"χαιρετισμός.py": 'λόγια = "Γεια"\n', "check.py": _LOGGING_CHECK},
        steps=steps,
        ask='Άλλαξε το "Γεια" στο χαιρετισμός.py σε "Καλησπέρα" και τρέξε `python check.py`.',
        reply=reply,
        one_shot=one_shot,
    )
    assert (root / "runs.txt").read_text(encoding="utf-8").splitlines() == ["run"]
    # The answer comes once, with no line that says something is still open.
    assert len(asked) == len(steps) + 1
    assert finals == [reply]


@pytest.mark.parametrize("one_shot", [False, True])
@pytest.mark.parametrize(
    ("result", "text"), [("αναφορά.csv", "είδη,σύνολο\n2,7\n"), ("bericht.md", "# Übersicht\n")]
)
def test_an_asked_command_that_makes_the_asked_file_leaves_nothing_open(
    tmp_path, monkeypatch, one_shot, result, text
):
    steps = [
        (
            TOOL_NAME,
            {
                "paths": [{"name": result, "directory": "", "role": "required_output"}],
                "commands": ["python make.py"],
            },
        ),
        _call("shell_run", "python make.py"),
        ("fs_read", {"path": result}),
    ]
    reply = f"Έτοιμο: {result}."
    root, asked, finals = _run_scripted(
        tmp_path,
        monkeypatch,
        files={
            "make.py": f"open({result!r}, 'w', encoding='utf-8').write({text!r})\nprint('ok')\n"
        },
        steps=steps,
        ask=f"Τρέξε `python make.py` για να φτιάξεις το {result}.",
        reply=reply,
        one_shot=one_shot,
    )
    assert (root / result).read_text(encoding="utf-8") == text
    assert len(asked) == len(steps) + 1
    assert finals == [reply]


def test_the_answer_is_asked_to_name_a_file_that_was_removed_or_changed_by_hand(
    tmp_path, monkeypatch
):
    edit = {"op": "replace_exact", "target": "run", "replacement": "έλεγχος"}
    steps = [
        ("fs_write", {"path": "πρόχειρο.txt", "content": "δοκιμή"}),
        _call("shell_run", "python check.py"),
        ("fs_read", {"path": "runs.txt"}),
        ("fs_edit", {"path": "runs.txt", "edits": [edit]}),
        ("fs_delete", {"path": "σημειώσεις.txt"}),
        # Its own helper file needs no word.
        ("fs_delete", {"path": "πρόχειρο.txt"}),
    ]
    _, asked, _ = _run_scripted(
        tmp_path,
        monkeypatch,
        files={
            "χαιρετισμός.py": 'λόγια = "Γεια"\n',
            "check.py": _LOGGING_CHECK,
            "σημειώσεις.txt": "παλιά",
        },
        steps=steps,
        ask="Τρέξε το check.py και τακτοποίησε τον φάκελο.",
        reply="Έτοιμο.",
        one_shot=False,
    )
    notes = [json.loads(result).get("name_in_your_answer") for result in asked[-1]]
    assert notes == [
        None,
        None,
        None,
        "Say this in your answer: you changed by hand what a command wrote: runs.txt.",
        "Say this in your answer: you removed σημειώσεις.txt.",
        None,
    ]


def test_only_what_a_command_made_by_itself_is_named_when_it_is_changed_by_hand(
    tmp_path, monkeypatch
):
    def edit(path, old, new):
        change = {"op": "replace_exact", "target": old, "replacement": new}
        return ("fs_edit", {"path": path, "edits": [change]})

    steps = [
        # Sources that a formatter went over, or a command moved, are the project's as before.
        _call("shell_run", "python fmt.py"),
        ("fs_read", {"path": "κώδικας.py"}),
        edit("κώδικας.py", "x = 1", "x = 2"),
        _call("shell_run", "mv alt.txt neu.txt"),
        ("fs_read", {"path": "neu.txt"}),
        edit("neu.txt", "alt", "neu"),
        # Alysis wrote this one itself, by a command that names it.
        _call("shell_run", "printf 'y = 1\\n' > νέο.py"),
        ("fs_read", {"path": "νέο.py"}),
        edit("νέο.py", "y = 1", "y = 2"),
        # What the check left stays its own under another name.
        _call("shell_run", "python check.py"),
        _call("shell_run", "mv runs.txt log.txt"),
        ("fs_read", {"path": "log.txt"}),
        edit("log.txt", "run", "ok"),
    ]
    root, asked, _ = _run_scripted(
        tmp_path,
        monkeypatch,
        files={
            "κώδικας.py": "x=1\n",
            "fmt.py": (
                "from pathlib import Path\n"
                "path = Path('κώδικας.py')\n"
                "text = path.read_text(encoding='utf-8')\n"
                "path.write_text(text.replace('x=1', 'x = 1'), encoding='utf-8')\n"
            ),
            "alt.txt": "alt",
            "χαιρετισμός.py": 'λόγια = "Γεια"\n',
            "check.py": _LOGGING_CHECK,
        },
        steps=steps,
        ask="Setze x auf 2, lege νέο.py an und lass check.py laufen.",
        reply="Fertig.",
        one_shot=False,
    )
    assert (root / "κώδικας.py").read_text(encoding="utf-8") == "x = 2\n"
    assert (root / "νέο.py").read_text(encoding="utf-8") == "y = 2\n"
    notes = [json.loads(result).get("name_in_your_answer") for result in asked[-1]]
    assert notes == [None] * 12 + [
        "Say this in your answer: you changed by hand what a command wrote: log.txt."
    ]


def test_a_moved_file_and_own_helper_files_need_no_word_in_the_answer(tmp_path, monkeypatch):
    steps = [
        _call("shell_run", "mv παλιό.txt νέο.txt"),
        _call("shell_run", "mkdir alt && mv brief.txt alt/brief.txt"),
        ("fs_move", {"source_path": "d.txt", "destination_path": "e.txt"}),
        # A helper file by a command that names it, moved, then removed.
        _call("shell_run", "echo x > δοκιμή.txt"),
        _call("shell_run", "mv δοκιμή.txt weg.txt"),
        _call("shell_run", "rm weg.txt"),
        # What the project's own check left was not made on purpose, and neither was a file from
        # before.
        _call("shell_run", "python check.py"),
        _call("shell_run", "rm runs.txt"),
        ("fs_delete", {"path": "alt/brief.txt"}),
    ]
    root, asked, _ = _run_scripted(
        tmp_path,
        monkeypatch,
        files={
            "παλιό.txt": "α",
            "brief.txt": "b",
            "d.txt": "d",
            "χαιρετισμός.py": 'λόγια = "Γεια"\n',
            "check.py": _LOGGING_CHECK,
        },
        steps=steps,
        ask="Benenne die Dateien um und räume auf.",
        reply="Fertig.",
        one_shot=False,
    )
    assert (root / "νέο.txt").exists() and (root / "e.txt").exists()
    notes = [json.loads(result).get("name_in_your_answer") for result in asked[-1]]
    assert notes == [None] * 7 + [
        "Say this in your answer: you removed runs.txt.",
        "Say this in your answer: you removed alt/brief.txt.",
    ]


@pytest.mark.parametrize("one_shot", [False, True])
def test_new_code_an_asked_command_writes_still_needs_a_check(tmp_path, monkeypatch, one_shot):
    steps = [
        (TOOL_NAME, {"paths": [], "commands": ["python check.py"]}),
        _call("shell_run", "python check.py"),
    ]
    _, _, finals = _run_scripted(
        tmp_path,
        monkeypatch,
        files={"check.py": "open('neu.py', 'w').write('kaputt(')\nprint('ok')\n"},
        steps=steps,
        ask="Τρέξε `python check.py`.",
        reply="Έτοιμο.",
        one_shot=one_shot,
    )
    assert finals != ["Έτοιμο."]
