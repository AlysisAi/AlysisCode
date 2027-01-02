"""An owl asks once about a new or a deleted file outside its folder, and gets no more by it."""

from __future__ import annotations

import json
import os

import pytest
from test_one_card_for_a_new_outside_file import TEXT, _Chat, _Person

from alysis_code.acp.owl_consent import consent_key
from alysis_code.acp.owl_decisions import approval_card
from alysis_code.acp.owl_permission_rules import step_of
from alysis_code.agent.errors import AgentRuntimeError, ApprovalDeclinedError
from alysis_code.surface import StandingApproval


class _Owls(_Person):
    owl_decision_policy = True


@pytest.fixture
def owl(tmp_path, monkeypatch):
    def start(person=None, **options) -> _Chat:
        return _Chat(tmp_path, monkeypatch, person or _Owls(), **options)

    return start


def _file(chat: _Chat, name: str, text: str = "κείμενο\n"):
    path = chat.outside / name
    path.write_text(text, encoding="utf-8")
    return path


def _delete(chat: _Chat, *paths):
    named = {"path": str(paths[0])} if len(paths) == 1 else {"paths": [str(p) for p in paths]}
    return chat.tools["fs_delete"].run(named)


def _card(chat: _Chat, arguments: dict) -> dict:
    [request] = chat.person.requests
    from alysis_code.approval_scope import approval_request_is_destructive

    payload = {
        "approval_kind": request.kind,
        "reason": request.reason,
        "preview": request.preview,
        "files": request.files,
        "destructive": approval_request_is_destructive(request),
        "metadata": dict(request.metadata),
    }
    return approval_card(payload, {"rawInput": arguments}, workspace=chat.root)


@pytest.mark.parametrize("name", ["report.txt", "Αναφορά πωλήσεων.txt", "報告.md"])
def test_a_new_file_takes_one_card_that_names_it_and_has_its_text(owl, name) -> None:
    chat = owl()
    chat.write(chat.outside / name)
    assert (chat.outside / name).read_text(encoding="utf-8") == TEXT
    card = _card(chat, {"path": str(chat.outside / name), "content": TEXT})
    assert card["title"] == "Create this file outside the owl's folder?"
    assert card["raw"]["operationId"] == "fileCreateOutside" and "warning" not in card
    assert card["details"] == [
        {"label": "File", "value": name},
        {"label": "Folder", "value": str(chat.outside)},
    ]
    assert json.loads(card["raw"]["request"])["content"] == TEXT


@pytest.mark.parametrize("names", [["σημείωση.txt"], ["a.txt", "Größe.txt", "報告.txt"]])
def test_a_delete_takes_one_card_that_names_every_file_and_warns(owl, names) -> None:
    chat = owl()
    kept, paths = _file(chat, "stays.txt"), [_file(chat, name) for name in names]
    _delete(chat, *paths)
    assert kept.exists() and not any(path.exists() for path in paths)
    card = _card(chat, {"paths": [str(path) for path in paths]})
    assert card["title"].startswith("Delete th") and "outside the owl's folder" in card["title"]
    assert card["details"][0]["value"].splitlines() == names
    assert (card["intent"], card["warning"]) == ("destructive", "irreversible")


def test_the_one_card_for_a_delete_goes_to_a_person_every_time(owl) -> None:
    chat = owl()
    _delete(chat, _file(chat, "a.txt"))
    [request] = chat.person.requests
    # What keeps Full access, a saved answer and "for this chat" from answering it.
    for flag in ("always_ask_person", "mandatory_explicit_approval", "allow_for_session_disabled"):
        assert request.metadata[flag] is True, flag
    assert consent_key("owl", {"metadata": dict(request.metadata)}) is None


@pytest.mark.parametrize("step", ["edit", "overwrite"])
def test_a_change_to_a_file_nobody_let_it_read_keeps_its_two_cards(owl, step) -> None:
    chat = owl()
    path = _file(chat, "τιμές.txt", "900\n")
    if step == "edit":
        chat.edit(path, "900", "1200")
    else:
        chat.write(path, "1200\n")
    folder, change = chat.person.requests
    assert (folder.kind, change.kind) == ("sandbox_access", f"fs_{step.replace('over', '')}")
    assert "includes_change" not in folder.metadata and "-900" in change.preview


def test_a_no_does_nothing(owl) -> None:
    chat = owl(_Owls(allow=lambda request: False))
    path = _file(chat, "a.txt")
    with pytest.raises(ApprovalDeclinedError):
        _delete(chat, path)
    with pytest.raises(ApprovalDeclinedError):
        chat.write(chat.outside / "νέο.txt")
    assert path.exists() and not (chat.outside / "νέο.txt").exists()
    assert chat.person.kinds == ["sandbox_access"] * 2


def test_an_answer_covers_one_call(owl) -> None:
    chat = owl()
    chat.write(chat.outside / "a.txt")
    chat.write(chat.outside / "b.txt")
    _delete(chat, chat.outside / "a.txt")
    _delete(chat, chat.outside / "b.txt")
    assert chat.person.kinds == ["sandbox_access"] * 4


@pytest.mark.parametrize("what", ["changed", "replaced"])
def test_a_file_that_changes_while_the_card_is_open_asks_again_and_still_a_person(
    owl, what
) -> None:
    person = _Owls(allow=lambda request: request.kind == "sandbox_access")
    chat = owl(person)
    path = _file(chat, "a.txt")

    def meanwhile() -> None:
        if what == "changed":
            path.write_text("work of the last minute\n")
        else:
            os.replace(_file(chat, "new.txt"), path)

    person.during = meanwhile
    with pytest.raises(ApprovalDeclinedError):
        _delete(chat, path)
    assert person.kinds == ["sandbox_access", "fs_delete"] and path.exists()
    assert person.requests[1].metadata["always_ask_person"] is True


def test_a_file_that_appears_while_the_card_is_open_is_not_replaced_unasked(owl) -> None:
    person = _Owls(allow=lambda request: request.kind == "sandbox_access")
    chat = owl(person)
    target = chat.outside / "νέο.txt"
    person.during = lambda: target.write_text("someone else's\n")
    with pytest.raises(ApprovalDeclinedError):
        chat.write(target)
    assert target.read_text() == "someone else's\n"
    assert person.kinds == ["sandbox_access", "fs_write"]


@pytest.mark.parametrize("step", ["new", "delete"])
@pytest.mark.parametrize("name", [".env", "id_rsa"])
def test_a_file_with_passwords_keeps_its_own_question(owl, step, name) -> None:
    chat = owl()
    if step == "new":
        chat.write(chat.outside / name)
    else:
        _delete(chat, _file(chat, name))
    assert len(chat.person.requests) >= 2
    assert all("includes_change" not in request.metadata for request in chat.person.requests)


@pytest.mark.parametrize("outcome", ["allow", "ask_person", "deny"])
@pytest.mark.parametrize("kind", ["sandbox_access", "own step"])
@pytest.mark.parametrize("step", ["fs_write", "fs_delete"])
def test_a_rule_about_either_question_keeps_them_apart(owl, step, kind, outcome) -> None:
    about = step if kind == "own step" else kind
    person = _Owls(rule=lambda r: StandingApproval(outcome, "rule") if r.kind == about else None)
    chat = owl(person)
    path = chat.outside / "a.txt"
    if step == "fs_delete":
        _file(chat, "a.txt")

    def run():
        return chat.write(path) if step == "fs_write" else _delete(chat, path)

    if outcome == "deny":
        with pytest.raises(AgentRuntimeError):
            run()
        assert path.exists() is (step == "fs_delete")
    else:
        run()
        assert person.kinds == ["sandbox_access", step]


@pytest.mark.parametrize("outcome", ["ask_person", "deny"])
@pytest.mark.parametrize("step", ["fs_write", "fs_delete"])
def test_a_rule_that_starts_while_the_card_is_open_still_counts(owl, step, outcome) -> None:
    rules = []
    person = _Owls(
        rule=lambda r: rules[0] if rules and r.kind == step else None,
        allow=lambda r: r.kind == "sandbox_access",
    )
    chat = owl(person)
    path = chat.outside / "a.txt"
    if step == "fs_delete":
        _file(chat, "a.txt")
    person.during = lambda: rules.append(StandingApproval(outcome, "rule"))
    with pytest.raises((AgentRuntimeError, ApprovalDeclinedError)):
        chat.write(path) if step == "fs_write" else _delete(chat, path)
    assert path.exists() is (step == "fs_delete")


def test_the_owls_own_folder_asks_as_before(owl) -> None:
    chat = owl()
    path = chat.root / "a.txt"
    path.write_text("x")
    _delete(chat, path)
    [request] = chat.person.requests
    assert request.kind == "fs_delete" and request.metadata["always_ask_person"] is True


def test_a_rule_in_the_persons_words_is_read_against_the_whole_step(owl) -> None:
    chat = owl()
    chat.write(chat.outside / "νέο.txt")
    [request] = chat.person.requests
    payload = {"approval_kind": request.kind, "metadata": dict(request.metadata)}
    step = step_of(payload, None, {"path": "νέο.txt"})
    assert (step["kind"], step["includes"]) == ("sandbox_access", "fs_write")
    payload["metadata"].pop("includes_change")
    assert "includes" not in step_of(payload, None, {"path": "νέο.txt"})
