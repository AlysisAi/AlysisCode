"""Replay the voice cassettes without provider accounts or external effects."""

import json
import re
from pathlib import Path

import pytest

from alysis_code.acp.owl_text import screened_prose
from alysis_code.bots.owl_language import language_violations, main

FIXTURE = Path(__file__).parent / "fixtures" / "owls_voice.json"
CASSETTE = json.loads(FIXTURE.read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASSETTE, ids=[case["id"] for case in CASSETTE])
def test_owl_voice_cassette(case):
    spoken = []
    card = None
    proofs = set()
    for kind, text in case["recorded"]:
        if kind in {"ack", "milestone", "reply"}:
            assert not language_violations(text, reply=kind == "reply")
            spoken.append(text)
            if kind == "reply" and "requiredProof" in case:
                assert case["requiredProof"] in proofs
        elif kind == "proof":
            proofs.add(text)
        elif kind == "card":
            assert card is None
            card = text
    if card:
        assert not any(card.casefold() in line.casefold() for line in spoken)
    for kind, text in case["recorded"]:
        if kind in {"ack", "milestone", "reply"}:
            assert (
                screened_prose(
                    text,
                    private_values={"internal.read_private", "internal-call-441"},
                    questions=[card] if card else [],
                )
                == text
            )
    transcript = "\n".join(spoken)
    assert re.search(case["allow"], transcript, re.I | re.M)
    assert not re.search(case["forbid"], transcript, re.I | re.M)


def test_cassette_is_in_the_language_gate(monkeypatch, tmp_path):
    assert len({case["id"] for case in CASSETTE}) == len(CASSETTE) == 21
    monkeypatch.setattr("sys.argv", ["owl_language", "--cassette", str(FIXTURE)])
    assert main() == 0
    invalid = [{**CASSETTE[0], "recorded": [["reply", "owls.chat.failed"]]}]
    changed = tmp_path / "cassette.json"
    changed.write_text(json.dumps(invalid), encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["owl_language", "--cassette", str(changed)])
    assert main() == 1
