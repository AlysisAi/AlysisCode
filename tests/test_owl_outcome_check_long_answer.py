"""Reading the checking model's answer takes time in step with its length, whatever it holds."""

from __future__ import annotations

import time

import pytest

from alysis_code.agent.owl_outcome_check import parse_outcome_verdict, parse_result_verdict


def _seconds(content: str) -> float:
    start = time.perf_counter()
    with pytest.raises(ValueError):
        parse_result_verdict(content)
    return time.perf_counter() - start


def test_an_open_code_block_of_spaces_is_read_at_once():
    assert _seconds("```json" + " " * 2500 + "{") < 2
    assert _seconds("```json" + "\n" * 200_000 + "{") < 2
    assert _seconds("```json\n{" + " " * 200_000 + "x") < 2


def test_thinking_that_never_closes_is_read_at_once():
    assert _seconds("<think>a" * 12_500) < 2
    assert _seconds("<think>a" * 25_000 + "```" + " \n" * 50_000 + "x") < 2


@pytest.mark.parametrize(
    "content",
    [
        '{"claims_result": true}',
        '<think>{"claims_result": false}</think>{"claims_result": true}',
        '<THINK>no</Think> ```json\n{"claims_result": true}\n```',
        '```JSON{"claims_result": true}``` and ```{"claims_result": false}```',
        'So:\n```\n\n  {"claims_result": true}  \n\n``` <think>{"claims_result": false}',
        '</think><think>a<think>b</think>```{"claims_result": true}```</think>',
        '````{"claims_result": true}````',
    ],
)
def test_the_answer_is_read_as_before(content):
    assert parse_result_verdict(content) is True


def test_an_open_code_block_still_gives_its_answer():
    assert parse_result_verdict('```json\n{"claims_result": false}') is False
    claims = parse_outcome_verdict(
        '<think>x</think>```json\n{"steps": [{"id": "s1", "claims_done": true, "sentence": "Done."}]}\n```',
        {"s1"},
    )
    assert [(claim.id, claim.claims_done, claim.sentence) for claim in claims] == [
        ("s1", True, "Done.")
    ]
