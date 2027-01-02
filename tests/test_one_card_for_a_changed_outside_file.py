"""One card for changing a file outside the project whose reading is allowed already, and no more."""

from __future__ import annotations

import json
import os
from functools import partial

import pytest
from test_one_card_for_a_new_outside_file import _Chat, _Person

from alysis_code.acp.owl_decisions import approval_card
from alysis_code.acp.owl_permission_rules import step_of
from alysis_code.acp.owl_routine_folders import RoutineFolders
from alysis_code.agent.errors import AgentRuntimeError, ApprovalDeclinedError
from alysis_code.surface import StandingApproval

OLD, NEW = "Καφές 900\nBrötchen 2\n", "Καφές 1200\nBrötchen 2\n"


class _Owls(_Person):
    owl_decision_policy = True


def _reads_its_chats(folder, person):
    """The standing answer of a routine's run, as the bridge gives it (ide/stdio_bridge.py)."""
    lets_read = RoutineFolders((str(folder.resolve()),), str(folder.resolve())).lets_read

    def rule(request):
        if lets_read(request):
            return StandingApproval("allow", "a routine reads its own owl's chats", settled=True)
        return None

    person.rule = rule


@pytest.fixture(params=["own chat", "read this turn"])
def allowed(request, tmp_path, monkeypatch):
    """Start a chat that may read ``name`` already, with only the cards that follow counted."""

    def start(name="τιμές.txt", *, person=None, text=OLD, **options):
        chat = _Chat(tmp_path, monkeypatch, person or _Owls(), **options)
        path = chat.outside / name
        path.write_bytes(text.encode("utf-8") if isinstance(text, str) else text)
        if request.param == "own chat":
            _reads_its_chats(chat.outside, chat.person)
        else:
            answer, chat.person.answer = chat.person.answer, lambda _: True
            chat.read(path)
            chat.person.answer = answer
            chat.person.requests.clear()
        chat.own = request.param == "own chat"
        return chat, path

    return start


def _change(chat, path, step):
    return chat.edit(path, "900", "1200") if step == "fs_edit" else chat.write(path, NEW)


def _card(chat, arguments):
    [request] = chat.person.requests
    payload = {
        "approval_kind": request.kind,
        "reason": request.reason,
        "preview": request.preview,
        "files": request.files,
        "metadata": dict(request.metadata),
    }
    return approval_card(payload, {"rawInput": arguments}, workspace=chat.root)


steps = pytest.mark.parametrize("step", ["fs_edit", "fs_write"])


@steps
@pytest.mark.parametrize("name", ["prices.txt", "τιμές Μαΐου.txt", "Preisübersicht.md"])
def test_one_card_shows_the_exact_change(allowed, step, name) -> None:
    chat, path = allowed(name)
    _change(chat, path, step)
    assert path.read_text(encoding="utf-8") == NEW
    [request] = chat.person.requests
    assert request.kind == "sandbox_access"
    assert json.loads(request.preview)["diff"][3:] == ["-Καφές 900", "+Καφές 1200", " Brötchen 2"]
    assert f"Change a file outside this task's folder: {path}; " in request.reason
    assert "for this step only" in request.reason
    assert request.metadata["includes_change"] == step
    assert request.metadata["allow_for_session_disabled"] is True


@steps
def test_the_owls_card_names_the_file_and_never_calls_it_new(allowed, step) -> None:
    chat, path = allowed()
    _change(chat, path, step)
    card = _card(chat, {"path": str(path), "content": NEW})
    file = {"label": "File", "value": path.name}
    if chat.own:
        assert card["title"] == "Change this file from the owl's chat?"
        assert card["raw"]["operationId"] == "fileChangeChat"
        assert card["details"] == [file]
    else:
        assert card["title"] == "Change this file outside the owl's folder?"
        assert card["raw"]["operationId"] == "fileChangeOutside"
        assert card["details"] == [file, {"label": "Folder", "value": str(chat.outside)}]
    assert json.loads(card["raw"]["request"])["content"] == NEW
    [request] = chat.person.requests
    payload = {"approval_kind": request.kind, "metadata": dict(request.metadata)}
    assert step_of(payload, None, {"path": path.name})["includes"] == step


def test_a_text_too_long_for_the_card_says_so_after_the_files_path(allowed) -> None:
    chat, path = allowed()
    text = "Γραμμή\n" * 2_000
    # As a model may write it: the long text first.
    chat.tools["fs_write"].run({"content": text, "path": str(path)})
    request = _card(chat, {"content": text, "path": str(path)})["raw"]["request"]
    assert request.endswith("…") and len(request) == 8_000
    assert json.dumps(str(path), ensure_ascii=False) in request


@steps
def test_a_no_leaves_the_file_untouched(allowed, step) -> None:
    chat, path = allowed(person=_Owls(allow=lambda request: False))
    before = path.stat()
    with pytest.raises(ApprovalDeclinedError):
        _change(chat, path, step)
    assert path.read_text(encoding="utf-8") == OLD
    assert (path.stat().st_ino, path.stat().st_mtime_ns) == (before.st_ino, before.st_mtime_ns)
    assert len(chat.person.requests) == 1


@steps
@pytest.mark.parametrize("what", ["changed", "replaced"])
def test_a_file_that_changes_while_the_card_is_open_asks_again(allowed, step, what) -> None:
    person = _Owls(allow=lambda request: request.kind == "sandbox_access")
    chat, path = allowed(person=person)
    other = OLD + "work of the last minute\n" if what == "changed" else OLD

    def meanwhile() -> None:
        if what == "changed":
            path.write_text(other, encoding="utf-8")
        else:
            (chat.outside / "new.txt").write_text(other, encoding="utf-8")
            os.replace(chat.outside / "new.txt", path)

    person.during = meanwhile
    with pytest.raises(ApprovalDeclinedError):
        _change(chat, path, step)
    assert person.kinds == ["sandbox_access", step]
    assert path.read_text(encoding="utf-8") == other


@steps
def test_an_answer_covers_one_change_of_one_file(allowed, step) -> None:
    chat, path = allowed()
    second = chat.outside / "b.txt"
    second.write_text(OLD, encoding="utf-8")
    _change(chat, path, step)
    path.write_text(OLD, encoding="utf-8")  # no longer what Alysis wrote
    _change(chat, path, step)
    _change(chat, second, step)
    assert chat.person.kinds == ["sandbox_access"] * 3


@steps
@pytest.mark.parametrize("outcome", ["allow", "ask_person", "deny"])
@pytest.mark.parametrize("about", ["place", "change"])
def test_a_rule_about_either_question_keeps_them_apart(allowed, step, about, outcome) -> None:
    chat, path = allowed()
    before = chat.person.rule

    def rule(request):
        place = request.kind == "sandbox_access" and request.metadata["access"] == "write"
        if place if about == "place" else request.kind == step:
            return StandingApproval(outcome, "rule")
        return before(request)

    chat.person.rule = rule
    if outcome == "deny":
        with pytest.raises(AgentRuntimeError):
            _change(chat, path, step)
        assert path.read_text(encoding="utf-8") == OLD
    else:
        _change(chat, path, step)
        assert chat.person.kinds == ["sandbox_access", step]
    assert all("includes_change" not in request.metadata for request in chat.person.requests)


@steps
@pytest.mark.parametrize("outcome", ["ask_person", "deny"])
def test_a_rule_about_reading_keeps_the_text_off_the_first_card(allowed, step, outcome) -> None:
    chat, path = allowed()
    chat.person.rule = lambda request: (
        StandingApproval(outcome, "rule") if request.metadata.get("access") == "read" else None
    )
    _change(chat, path, step)
    place, change = chat.person.requests
    assert "Καφές" not in place.preview.split("\n{")[0] and "includes_change" not in place.metadata
    assert change.kind == step


@steps
def test_reading_that_was_allowed_before_the_last_message_no_longer_counts(
    tmp_path, monkeypatch, step
) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Owls())
    path = chat.outside / "τιμές.txt"
    path.write_text(OLD, encoding="utf-8")
    chat.read(path)
    chat.say("und jetzt der Preis")
    chat.person.requests.clear()
    _change(chat, path, step)
    assert chat.person.kinds == ["sandbox_access", step]


@steps
def test_a_file_beside_the_owls_chats_keeps_its_two_cards(tmp_path, monkeypatch, step) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Owls())
    own = tmp_path / "chat"
    own.mkdir()
    _reads_its_chats(own, chat.person)
    path = chat.outside / "τιμές.txt"
    path.write_text(OLD, encoding="utf-8")
    _change(chat, path, step)
    assert chat.person.kinds == ["sandbox_access", step]


@steps
@pytest.mark.parametrize("name", [".env", "id_rsa"])
def test_a_file_that_may_hold_a_secret_is_not_shown(allowed, step, name) -> None:
    # Reading it in the same turn took a card of its own, which counts for that read only.
    chat, path = allowed("notes.txt")
    secret = chat.outside / name
    secret.write_text(OLD, encoding="utf-8")
    _change(chat, secret, step)
    assert len(chat.person.requests) >= 2
    for request in chat.person.requests:
        assert "includes_change" not in request.metadata
        assert "-Καφές 900" not in request.preview


@pytest.mark.skipif(os.name == "nt", reason="links need a right of their own on Windows")
@steps
def test_a_link_is_not_followed_onto_the_card(allowed, step, tmp_path) -> None:
    chat, path = allowed()
    elsewhere = tmp_path / "private.txt"
    elsewhere.write_text(OLD, encoding="utf-8")
    link = chat.outside / "link.txt"
    link.symlink_to(elsewhere)
    try:
        _change(chat, link, step)
    except Exception:  # noqa: BLE001 - refused or asked about as before; only the card matters
        pass
    assert all("includes_change" not in request.metadata for request in chat.person.requests)


@steps
def test_an_older_encoding_and_line_ends_are_kept(allowed, step) -> None:
    chat, path = allowed(text=OLD.replace("\n", "\r\n").encode("utf-16"))
    _change(chat, path, step)
    assert path.read_bytes().decode("utf-16") == NEW.replace("\n", "\r\n")
    [request] = chat.person.requests
    assert "-Καφές 900" in request.preview and " Brötchen 2" in request.preview


@steps
def test_an_encoding_nobody_can_tell_keeps_its_own_question(allowed, step) -> None:
    chat, path = allowed(text="Preis 900 für Käse\n".encode("cp1252"))
    if step == "fs_edit":
        chat.edit(path, "900", "1200")
    else:
        chat.write(path, "Preis 1200\n")
    assert len(chat.person.requests) == 2


def test_an_edit_that_does_not_fit_says_so_and_changes_nothing(allowed) -> None:
    chat, path = allowed()
    with pytest.raises(Exception, match="(?i)not found|match"):
        chat.edit(path, "Τσάι 5", "Τσάι 6")
    assert path.read_text(encoding="utf-8") == OLD


def test_a_routine_that_asks_about_reading_this_file_shows_two_cards(tmp_path, monkeypatch) -> None:
    chat = _Chat(tmp_path, monkeypatch, _Owls())
    path = chat.outside / "τιμές.txt"
    path.write_text(OLD, encoding="utf-8")
    folder = str(chat.outside.resolve())
    lets_read = partial(
        RoutineFolders((folder,), folder).lets_read,
        asked_about=lambda asked: "τιμές" in asked.command,
    )
    chat.person.rule = lambda request: (
        StandingApproval("allow", "", settled=True) if lets_read(request) else None
    )
    chat.edit(path, "900", "1200")
    assert chat.person.kinds == ["sandbox_access", "fs_edit"]
