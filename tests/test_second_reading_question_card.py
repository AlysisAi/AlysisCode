"""Second reading: a question card nobody answered stays "no answer", also when the owl asks it again."""

from __future__ import annotations

import json

from alysis_code.acp.owl_decisions import OwlQuestions

_ASK = {"question": "Send the door code to Dana?", "options": ["Send it", "Don't send it"]}


def _questions(outcome: str) -> OwlQuestions:
    questions = OwlQuestions()

    def publish(card: dict) -> None:
        if "text" in card and outcome == "skipped":
            questions.broker.dismiss(card["questionId"])
        elif "text" in card:
            questions.answer({"type": "answer", "questionId": card["questionId"], "optionId": "2"})

    questions.begin(publish)
    return questions


def test_a_skipped_card_asked_again_is_not_told_to_go_on_with_its_own_assumption() -> None:
    questions = _questions("skipped")
    first = questions.ask(dict(_ASK))
    assert first["status"] == "dismissed" and "answer" not in first

    again = questions.ask(dict(_ASK))
    said = json.dumps(again).lower()
    # This result stands outside the owl-source fence, as the person's word. It must not hand the
    # owl a go-ahead the person never gave.
    assert "answer" not in again
    assert "assumption" not in said
    assert "continue the task" not in said
    assert "do not assume" in said


def test_an_answered_card_asked_again_keeps_the_persons_answer_and_shows_no_second_card() -> None:
    questions = _questions("answered")
    first = questions.ask(dict(_ASK))
    assert first["status"] == "answered" and first["answer"] == "Don't send it"

    again = questions.ask(dict(_ASK))
    said = json.dumps(again).lower()
    assert "assumption" not in said and "continue the task" not in said
    assert "answer" not in again
