""" "Ask first" asks once about a new file outside the project, and allows no more than before."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from acceptance_declared import declared_contract
from test_approval_review import _reviewer, _Surface

import alysis_code.agent.artifact_output_observation as observation
from alysis_code.agent.artifact_output_observation import ArtifactOutputObserver
from alysis_code.agent.errors import AgentRuntimeError, ApprovalDeclinedError
from alysis_code.agent.tools_assembly import build_tools
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.sandbox_runner import HostShellRunner
from alysis_code.sandbox_settings import ShellSandboxSettings
from alysis_code.session_store import SessionStore
from alysis_code.surface import ApprovalDecision, StandingApproval

TEXT = "Πρώτη γραμμή\nsecond line\n"


class _Person(_Surface):
    """Answers cards; ``during`` runs while a card is open, as something else on the computer."""

    def __init__(self, *, allow=lambda request: True, rule=lambda request: None):
        super().__init__()
        self.answer, self.rule, self.during = allow, rule, None

    def request_approval(self, request):
        self.requests.append(request)
        if self.during is not None:
            during, self.during = self.during, None
            during()
        return ApprovalDecision(allow=self.answer(request))

    def standing_approval(self, request):
        return self.rule(request)

    @property
    def kinds(self) -> list[str]:
        return [request.kind for request in self.requests]


class _Chat:
    def __init__(
        self, tmp_path: Path, monkeypatch, person: _Person, *, mode="review", reviewer=None
    ):
        self.root = tmp_path / "project"
        self.root.mkdir(exist_ok=True)
        self.outside = tmp_path / "Έγγραφα"
        self.outside.mkdir(exist_ok=True)
        self.person = person
        self.store = SessionStore(
            sessions_dir=tmp_path / "sessions",
            enabled=True,
            session_id="chat",
            cwd=str(self.root),
            repo_root=None,
        )
        self.say("make the file")
        captured = []
        monkeypatch.setenv("ALYSIS_CONFIG_DIR", str(tmp_path / "config"))
        monkeypatch.setattr(
            "alysis_code.sandbox_runner.select_shell_sandbox_backend",
            lambda _: SimpleNamespace(backend="seatbelt"),
        )
        monkeypatch.setattr(
            "alysis_code.contained_read_tools.ContainedReadTools.for_settings", lambda *a: None
        )
        with monkeypatch.context() as patch:
            if os.name != "nt":
                patch.setattr(sys, "platform", "darwin")
            self.tools = build_tools(
                root=self.root,
                console=None,
                surface=person,
                store=self.store,
                mode=mode,
                yes=False,
                shell_runner=HostShellRunner(),
                runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
                approval_reviewer=reviewer(self.root) if reviewer else None,
                verification_enabled=False,
                artifact_output_access_sink=captured.append,
            )
        self.access = captured[0]

    def say(self, text: str) -> None:
        self.store.append("user_message", {"content": text})

    def write(self, path: Path, content: str = TEXT):
        return self.tools["fs_write"].run({"path": str(path), "content": content})

    def edit(self, path: Path, old: str, new: str):
        change = {"op": "replace_exact", "target": old, "replacement": new}
        return self.tools["fs_edit"].run({"path": str(path), "edits": [change]})

    def read(self, path: Path):
        return self.tools["fs_read"].run({"path": str(path)})

    def output(self, path: Path) -> ArtifactOutputObserver:
        contract = declared_contract(
            root=self.root, instruction=f'Save "{path}".', roles={str(path): "required_output"}
        )
        contract.task_id = "task"
        observer = ArtifactOutputObserver(contract, self.access)
        observer.contract = contract
        return observer


@pytest.mark.parametrize("name", ["report.txt", "Αναφορά πωλήσεων.txt", "νέος φάκελος/x.md"])
def test_a_new_file_takes_one_card_that_shows_everything(tmp_path, monkeypatch, name) -> None:
    person = _Person()
    chat = _Chat(tmp_path, monkeypatch, person)
    target = chat.outside / name
    observer = chat.output(target)
    assert not person.requests, "the file check waits for the write"

    chat.write(target)
    assert TEXT.splitlines()[0] in chat.read(target)["content"]
    observer.refresh(observer.contract)

    assert target.read_text(encoding="utf-8") == TEXT
    assert target in {Path(path) for path in observer.changed_paths}
    [card] = person.requests
    assert card.kind == "sandbox_access"
    # What the two cards said: where, that it is outside, which folder opens, and every line.
    assert f"Create a new file outside this task's folder: {target}" in card.reason
    assert f"change files in: {chat.outside}" in card.reason
    assert "for this step only" in card.reason
    assert json.loads(card.preview)["diff"][3:] == [f"+{line}" for line in TEXT.splitlines()]
    assert json.dumps(str(chat.outside), ensure_ascii=False) in card.preview
    assert str(target) in card.files
    assert card.metadata["allow_for_session_disabled"] is True


def test_a_long_document_is_saved_and_changed_after_cards_that_show_all_of_it(
    tmp_path, monkeypatch
) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    target = chat.outside / "Αναφορά.md"
    text = "".join(f"Γραμμή {number}: 報告\n" for number in range(3_000))
    chat.write(target, text)
    chat.edit(target, "Γραμμή 0:", text)

    assert target.read_text(encoding="utf-8").startswith(text)
    assert chat.person.kinds == ["sandbox_access", "sandbox_access", "fs_edit"]
    shown = json.loads(chat.person.requests[0].preview)["diff"][3:]
    assert shown == [f"+{line}" for line in text.splitlines()]
    assert "Γραμμή 2999: 報告" in chat.person.requests[1].command


def test_a_document_too_long_for_the_automatic_check_is_left_to_the_person(
    tmp_path, monkeypatch
) -> None:
    clients = []

    def reviewer(root):
        made, client, _ = _reviewer(root, [])
        clients.append(client)
        return made

    person = _Person()
    chat = _Chat(tmp_path, monkeypatch, person, mode="auto", reviewer=reviewer)
    target = chat.outside / "Αναφορά.md"
    chat.write(target, "κείμενο\n" * 9_000)
    assert target.exists() and clients and not any(client.calls for client in clients)
    assert person.kinds[0] == "sandbox_access"


def test_deny_writes_nothing_and_looks_at_nothing(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person(allow=lambda request: False))
    target = chat.outside / "report.txt"
    looked = []
    monkeypatch.setattr(observation.subprocess, "Popen", lambda *a, **k: looked.append(a))
    observer = chat.output(target)

    with pytest.raises(ApprovalDeclinedError):
        chat.write(target)
    observer.refresh(observer.contract)

    assert not target.exists() and not looked and len(chat.person.requests) == 1
    assert not observer.changed_paths


def test_the_answer_covers_one_call(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    chat.write(chat.outside / "a.txt")
    chat.write(chat.outside / "b.txt")
    assert chat.person.kinds == ["sandbox_access"] * 2
    # The same call again replaces a file that exists by now: folder and change, as before.
    chat.write(chat.outside / "a.txt", "other\n")
    assert chat.person.kinds == ["sandbox_access"] * 3 + ["fs_write"]


def test_an_existing_file_is_asked_about_as_before_and_not_shown_early(
    tmp_path, monkeypatch
) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person(allow=lambda r: r.kind == "sandbox_access"))
    target = chat.outside / "report.txt"
    target.write_text("private notes\n")
    with pytest.raises(ApprovalDeclinedError):
        chat.write(target)
    folder, change = chat.person.requests
    assert "private notes" not in folder.preview and "new file" not in folder.reason
    assert "-private notes" in change.preview
    assert target.read_text() == "private notes\n"


@pytest.mark.parametrize("found", ["someone else's text\n", ""])
def test_a_file_that_appears_while_the_card_is_open_is_asked_about(
    tmp_path, monkeypatch, found
) -> None:
    person = _Person(allow=lambda request: request.kind == "sandbox_access")
    chat = _Chat(tmp_path, monkeypatch, person)
    target = chat.outside / "report.txt"
    person.during = lambda: target.write_text(found)
    with pytest.raises(ApprovalDeclinedError):
        chat.write(target)
    assert person.kinds == ["sandbox_access", "fs_write"]
    assert target.read_text() == found


def test_a_file_that_appears_after_the_answer_is_not_replaced(tmp_path, monkeypatch) -> None:
    import alysis_code.agent.tools_assembly as assembly

    chat = _Chat(tmp_path, monkeypatch, _Person())
    target = chat.outside / "report.txt"
    write = assembly.write_prepared_fs_write

    def late(prepared, *, root):
        target.write_text("someone else's text\n")
        return write(prepared, root=root)

    monkeypatch.setattr(assembly, "write_prepared_fs_write", late)
    chat.write(target)
    assert target.read_text() == "someone else's text\n"


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")
@pytest.mark.parametrize("leads", ["sibling", "elsewhere"])
@pytest.mark.parametrize("when", ["before", "during"])
def test_a_link_never_turns_the_answer_into_another_file(
    tmp_path, monkeypatch, leads, when
) -> None:
    person = _Person(allow=lambda request: request.kind == "sandbox_access")
    chat = _Chat(tmp_path, monkeypatch, person)
    target = chat.outside / "report.txt"
    other = (chat.outside if leads == "sibling" else tmp_path) / "other.txt"

    def link():
        target.symlink_to(other)

    if when == "before":
        link()
    else:
        person.during = link
    with pytest.raises((AgentRuntimeError, ApprovalDeclinedError)):
        chat.write(target)
    assert not other.exists()
    if when == "before":
        assert all("new file" not in request.reason for request in person.requests)


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")
def test_a_link_that_appears_after_the_answer_asks_again(tmp_path, monkeypatch) -> None:
    import alysis_code.agent.tools_assembly as assembly

    person = _Person(allow=lambda request: request.kind == "sandbox_access")
    chat = _Chat(tmp_path, monkeypatch, person)
    target, other = chat.outside / "report.txt", chat.outside / "other.txt"
    prepare = assembly.prepare_fs_write

    def late(**kwargs):
        target.symlink_to(other)
        return prepare(**kwargs)

    monkeypatch.setattr(assembly, "prepare_fs_write", late)
    with pytest.raises(ApprovalDeclinedError):
        chat.write(target)
    assert person.kinds == ["sandbox_access", "fs_write"] and not other.exists()


@pytest.mark.skipif(os.name == "nt", reason="needs symbolic links")
def test_a_folder_swapped_while_the_card_is_open_stops_the_write(tmp_path, monkeypatch) -> None:
    person = _Person()
    chat = _Chat(tmp_path, monkeypatch, person)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()

    def swap():
        chat.outside.rename(tmp_path / "moved")
        chat.outside.symlink_to(elsewhere)

    person.during = swap
    with pytest.raises(AgentRuntimeError):
        chat.write(chat.outside / "report.txt")
    assert not list(elsewhere.iterdir())


@pytest.mark.parametrize("outcome", ["allow", "ask_person", "deny"])
@pytest.mark.parametrize("kind", ["sandbox_access", "fs_write"])
def test_a_rule_about_either_kind_decides_what_it_decided_before(
    tmp_path, monkeypatch, kind, outcome
) -> None:
    def rule(request):
        return StandingApproval(outcome, "rule") if request.kind == kind else None

    person = _Person(rule=rule)
    chat = _Chat(tmp_path, monkeypatch, person)
    target = chat.outside / "report.txt"
    if outcome == "deny":
        with pytest.raises(AgentRuntimeError):
            chat.write(target)
        assert not target.exists()
        assert person.kinds == ([] if kind == "sandbox_access" else ["sandbox_access"])
    else:
        chat.write(target)
        assert person.kinds == ["sandbox_access", "fs_write"]
    assert all("new file" not in request.reason for request in person.requests)


def test_a_rule_that_starts_while_the_card_is_open_still_counts(tmp_path, monkeypatch) -> None:
    rules = []
    person = _Person(rule=lambda r: rules[0] if rules and r.kind == "fs_write" else None)
    chat = _Chat(tmp_path, monkeypatch, person)
    person.during = lambda: rules.append(StandingApproval("deny", "rule"))
    with pytest.raises(AgentRuntimeError):
        chat.write(chat.outside / "report.txt")
    assert not (chat.outside / "report.txt").exists()


@pytest.mark.parametrize("name", [".env", "id_rsa"])
def test_a_sensitive_file_keeps_its_own_question(tmp_path, monkeypatch, name) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    chat.write(chat.outside / name)
    assert len(chat.person.requests) >= 2
    assert all("new file" not in request.reason for request in chat.person.requests)
    asked = len(chat.person.requests)
    chat.read(chat.outside / name)
    assert len(chat.person.requests) > asked


def test_only_the_unchanged_file_just_written_is_read_back_unasked(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person(allow=lambda r: r.metadata["access"] != "read"))
    target, neighbour = chat.outside / "report.txt", chat.outside / "notes.txt"
    neighbour.write_text("private\n")
    chat.write(target)
    chat.read(target)
    assert len(chat.person.requests) == 1

    with pytest.raises(ApprovalDeclinedError):
        chat.read(neighbour)
    with pytest.raises(ApprovalDeclinedError):
        chat.tools["fs_list"].run({"root_path": str(chat.outside)})
    chat.read(target)
    target.write_text("changed by someone else\n")
    with pytest.raises(ApprovalDeclinedError):
        chat.read(target)
    # Even with the old text back, it is no longer the file that was written.
    target.write_text(TEXT, encoding="utf-8")
    with pytest.raises(ApprovalDeclinedError):
        chat.read(target)


@pytest.mark.parametrize(
    ("name", "encoding"), [("σημείωση.txt", "utf-8"), ("Größe.csv", "utf-16"), ("a.txt", "cp1253")]
)
def test_the_file_an_allowed_edit_changed_is_read_back_unasked(
    tmp_path, monkeypatch, name, encoding
) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person(allow=lambda r: r.metadata.get("access") != "read"))
    target, neighbour = chat.outside / name, chat.outside / "notes.txt"
    target.write_text("Τιμή 900\r\nend\r\n", encoding=encoding, newline="")
    neighbour.write_text("private\n")
    chat.edit(target, "900", "1200")
    assert target.read_bytes() == "Τιμή 1200\r\nend\r\n".encode(encoding)
    asked = len(chat.person.requests)
    assert "1200" in chat.read(target)["content"]
    assert len(chat.person.requests) == asked

    with pytest.raises(ApprovalDeclinedError):
        chat.read(neighbour)
    target.write_text("changed by someone else\n")
    with pytest.raises(ApprovalDeclinedError):
        chat.read(target)


def test_reading_back_after_an_edit_ends_with_the_next_message(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person(allow=lambda r: r.metadata.get("access") != "read"))
    target = chat.outside / "τιμές.txt"
    target.write_text("900\n")
    chat.edit(target, "900", "1200")
    chat.say("και κάτι άλλο")
    with pytest.raises(ApprovalDeclinedError):
        chat.read(target)


def test_only_a_change_that_was_allowed_opens_the_file(tmp_path, monkeypatch) -> None:
    allowed = {"yes": False}
    person = _Person(
        allow=lambda r: (
            r.metadata.get("access") != "read" and (r.kind != "fs_edit" or allowed["yes"])
        )
    )
    chat = _Chat(tmp_path, monkeypatch, person)
    target = chat.outside / "report.txt"
    target.write_text("900\nand something private\n")
    with pytest.raises(ApprovalDeclinedError):
        chat.edit(target, "900", "1200")
    with pytest.raises(ApprovalDeclinedError):
        chat.read(target)
    # An edit that changes nothing is not a way to look into the file.
    allowed["yes"] = True
    chat.edit(target, "900", "900")
    with pytest.raises(ApprovalDeclinedError):
        chat.read(target)


def test_a_sensitive_file_is_not_read_back_after_an_edit(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person(allow=lambda r: r.metadata.get("access") != "read"))
    target = chat.outside / ".env"
    target.write_text("TOKEN=900\n")
    chat.edit(target, "900", "1200")
    with pytest.raises(ApprovalDeclinedError):
        chat.read(target)


def test_reading_back_ends_with_the_next_message(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    target = chat.outside / "report.txt"
    chat.write(target)
    chat.say("και κάτι άλλο")
    chat.read(target)
    assert len(chat.person.requests) == 2


def test_a_file_changed_during_the_read_is_not_handed_over(tmp_path, monkeypatch) -> None:
    import alysis_code.agent_loop as patched

    chat = _Chat(tmp_path, monkeypatch, _Person(allow=lambda r: r.metadata["access"] != "read"))
    target = chat.outside / "report.txt"
    chat.write(target)
    read = patched.fs_read

    def late(**kwargs):
        target.write_text("someone else's secret\n")
        return read(**kwargs)

    monkeypatch.setattr(patched, "fs_read", late)
    with pytest.raises(ApprovalDeclinedError):
        chat.read(target)


@pytest.mark.parametrize("outcome", ["ask_person", "deny"])
def test_rules_about_reading_apply_to_the_file_just_written(tmp_path, monkeypatch, outcome) -> None:
    def rule(request):
        reads = request.metadata.get("access") == "read" and request.kind == "sandbox_access"
        return StandingApproval(outcome, "rule") if reads else None

    chat = _Chat(tmp_path, monkeypatch, _Person(rule=rule, allow=lambda r: "Reads" not in r.reason))
    target = chat.outside / "report.txt"
    chat.write(target)
    with pytest.raises(AgentRuntimeError):
        chat.read(target)


def test_approve_for_me_keeps_every_review(tmp_path, monkeypatch) -> None:
    clients = []

    def reviewer(root):
        checked, client, _store = _reviewer(root, [{"decision": "allow"}] * 4)
        clients.append(client)
        return checked

    chat = _Chat(tmp_path, monkeypatch, _Person(), mode="auto", reviewer=reviewer)
    target = chat.outside / "report.txt"
    chat.output(target)
    chat.write(target)
    chat.read(target)
    # The file check, the folder to write in, and the folder to read from.
    assert len(clients[0].calls) == 3 and not chat.person.requests


def test_a_file_already_written_this_turn_is_checked_without_a_card(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    target = chat.outside / "report.txt"
    chat.write(target)
    observer = chat.output(target)
    observer.refresh(observer.contract)
    assert len(chat.person.requests) == 1 and not observer.deferred
    # The request's own spelling is the key, on Windows with forward slashes.
    assert {Path(path): seen.state for path, seen in observer.current.items()} == {target: "file"}


def test_a_write_elsewhere_does_not_look_at_the_requested_file(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    observer = chat.output(chat.outside / "report.txt")
    chat.write(chat.outside / "other.txt")
    assert observer.deferred and not observer.baseline


@pytest.mark.parametrize("allow", [True, False])
def test_another_writer_is_checked_with_todays_question(tmp_path, monkeypatch, allow) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person(allow=lambda request: allow))
    target = chat.outside / "drawing.png"
    observer = chat.output(target)
    if not allow:
        with pytest.raises(ApprovalDeclinedError):
            observer.ask_deferred()
        assert not observer.baseline
        return
    observer.ask_deferred()
    assert chat.person.kinds == ["fs_read"]
    target.write_bytes(b"saved by another program")
    observer.refresh(observer.contract)
    assert target in {Path(path) for path in observer.changed_paths}


def test_without_a_sandbox_the_check_is_asked_for_at_once(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Person())
    monkeypatch.setattr(
        "alysis_code.sandbox_runner.select_shell_sandbox_backend",
        lambda _: SimpleNamespace(backend="host"),
    )
    assert not chat.output(chat.outside / "report.txt").deferred
    assert chat.person.kinds == ["fs_read"]
    assert ShellSandboxSettings().mode == "strict"
