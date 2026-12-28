"""An owl makes a document that isn't there yet: like its other new files, it asks nothing first.
What a person already has is changed or replaced only after a card.

Real ACP, session, document and approval tools. Only the model is simulated.
"""

from __future__ import annotations

import hashlib
import json

import pytest

from alysis_code.agent.approval_rules import RULE_CHECK_PROMPT
from alysis_code.llm.types import LLMResponse
from tests.test_acp_session_load import workspace as workspace
from tests.test_owl_file_receipts import _Owl
from tests.test_owl_pictures import _run

DECK = {
    "title": "Αυτή η εβδομάδα",
    "slides": [{"title": "Αυτή η εβδομάδα", "body": ["Τρίτη: συνάντηση", "下周：报告"]}],
}
SPECS = {
    "pptx": DECK,
    "docx": {"title": "Semana", "blocks": [{"kind": "paragraph", "text": "Αυτή η εβδομάδα"}]},
    "xlsx": {"sheets": [{"name": "Semana", "rows": [["Día"], ["martes"]]}]},
}


class _DocumentOwl(_Owl):
    def __init__(self) -> None:
        super().__init__()
        self.rules_read = 0
        self.covered = ""

    def chat(self, *, messages, tools=None, **kwargs):
        if messages[0]["content"] == RULE_CHECK_PROMPT:
            self.rules_read += 1
            return LLMResponse(json.dumps({"1": self.covered}), [], {})
        return super().chat(messages=messages, tools=tools, **kwargs)


@pytest.fixture
def owl(workspace, monkeypatch):
    monkeypatch.setenv("ALYSIS_SHELL_SANDBOX_MODE", "off")
    return _DocumentOwl()


def _create(kind="pptx", name="εβδομάδα", **more):
    return (
        "document_operation",
        {
            "action": "create",
            "format": kind,
            "spec": json.dumps(SPECS[kind], ensure_ascii=False),
            "output": f"{name}.{kind}",
            **more,
        },
    )


# With ``check``, the document and the pictures of its pages are one question.
CHECKS = pytest.mark.parametrize("more", [{}, {"check": True}], ids=["made", "made and checked"])


@CHECKS
@pytest.mark.parametrize("kind", sorted(SPECS))
def test_an_owl_that_asks_first_makes_a_new_document_without_a_card(
    workspace, monkeypatch, owl, kind, more
):
    _run(workspace, monkeypatch, owl, _create(kind, **more), level="default")
    assert owl.asked_first == []
    assert (workspace / f"εβδομάδα.{kind}").is_file()


def test_looking_at_the_new_documents_pages_asks_nothing_either(workspace, monkeypatch, owl):
    check = ("artifact_check", {"path": "εβδομάδα.pptx"})
    _run(workspace, monkeypatch, owl, _create(), check, level="default")
    assert owl.asked_first == []


def test_checking_a_new_document_again_asks_nothing_either(workspace, monkeypatch, owl):
    check = ("artifact_check", {"path": "εβδομάδα.pptx"})
    _run(workspace, monkeypatch, owl, _create(check=True), check, level="default")
    assert owl.asked_first == []


@CHECKS
def test_changing_a_document_that_is_there_asks_as_before(workspace, monkeypatch, owl, more):
    _run(workspace, monkeypatch, owl, _create(), level="default")
    deck = workspace / "εβδομάδα.pptx"
    before = deck.read_bytes()
    notes = {
        "expected_source_sha256": hashlib.sha256(before).hexdigest(),
        "edits": [{"slide": 1, "speaker_notes": "Πες το αργά"}],
    }
    change = {"action": "edit", "source": deck.name, "output": deck.name, "spec": json.dumps(notes)}
    change |= more
    _run(workspace, monkeypatch, owl, ("document_operation", change), level="default")
    [asked] = owl.asked_first
    assert deck.name in json.dumps(asked["params"], ensure_ascii=False)
    assert deck.read_bytes() != before


@CHECKS
def test_making_it_again_in_place_of_the_first_one_asks(workspace, monkeypatch, owl, more):
    _run(workspace, monkeypatch, owl, _create(**more), _create(**more), level="default")
    assert len(owl.asked_first) == 1


@CHECKS
@pytest.mark.parametrize(("covered", "cards"), [("match", 1), ("uncertain", 1), ("no_match", 0)])
def test_a_rule_of_the_persons_still_asks_before_a_new_document(
    workspace, monkeypatch, owl, covered, cards, more
):
    owl.covered = covered
    rule = {"id": "r1", "effect": "ask", "text": "Πριν φτιάξεις παρουσίαση"}
    check = ("artifact_check", {"path": "εβδομάδα.pptx"})
    _run(workspace, monkeypatch, owl, _create(**more), check, level="default", rules=[rule])
    # Read once, for the document and not again for the pictures of its pages.
    assert owl.rules_read == 1
    assert len(owl.asked_first) == cards


def test_an_owl_that_only_reads_makes_no_document(workspace, monkeypatch, owl):
    _run(workspace, monkeypatch, owl, _create(), level="read_only")
    assert not (workspace / "εβδομάδα.pptx").exists()
