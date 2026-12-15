import json
from pathlib import Path

from jsonschema import Draft202012Validator

SCHEMA_PATH = Path(__file__).resolve().parents[1] / "contracts/owls-turn-events/schema.json"


def test_owls_wire_schema_is_standard_and_enforces_proof():
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    done = {
        "type": "turn.done",
        "v": 1,
        "turnId": "turn",
        "owlId": "owl",
        "seq": 0,
        "at": "2026-12-10T12:00:00Z",
        "outcome": "done",
        "summary": "Checked the report.",
        "proof": [],
    }
    assert not validator.is_valid(done)
    verified = {**done, "proof": [{"kind": "test", "ref": "receipt"}]}
    assert validator.is_valid(verified)
    assert validator.is_valid({**verified, "linkNotice": "unverified"})
    assert not validator.is_valid({**done, "linkNotice": "unverified"})
    for unsupported in (True, "verified", "arbitrary text", {"url": "https://example.test/"}):
        assert not validator.is_valid({**verified, "linkNotice": unsupported})
    assert validator.is_valid({"type": "turn.stop", "turnId": "turn"})
    assert not validator.is_valid({"type": "turn.stop", "turnId": "turn", "toolArgs": {}})
