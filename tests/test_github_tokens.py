"""GitHub's keys, the older ones and the newer app keys, stay out of everything that leaves."""

import base64
import json
import time

import pytest

from alysis_code.code_review import _redact_review_text
from alysis_code.feedback_report import _redact_bundle_text
from alysis_code.ide.protocol import redact_secrets
from alysis_code.ide.structured_state import _public_text
from alysis_code.private_text import without_private_text
from alysis_code.provider_telemetry import _redact_string


def _part(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _app_key(kind: str, algorithm: str, claims: dict, signature: bytes) -> str:
    header = _part(json.dumps({"alg": algorithm, "typ": "JWT"}).encode())
    body = _part(json.dumps(claims).encode())
    return f"gh{kind}_1234567_{header}.{body}.{_part(signature)}"


# Made up, and put together here so that no scan for keys stops at this file.
KEYS = {
    "older": "gh" + "s_" + "R4nd0mLettersForThisTest0nly12345678",
    "long signature": _app_key(
        "s", "RS256", {"iss": "github", "exp": 1790000000, "for": "x" * 60}, bytes(range(256))
    ),
    "short signature": _app_key("s", "ES256", {"iss": "github"}, bytes(range(100, 164))),
    # Base64 for links has "-" and "_" in it, here also as the last sign.
    "ends in a sign": _app_key("u", "ES256", {"iss": "github"}, b"\xfb\xef" * 32 + b"\xfb\xef\xbe"),
}
TEXTS = [
    "{}",
    '+    TOKEN_FOR_TESTS = ["{}"]',
    "git clone https://x-access-token:{}@github.com/octo/app.git",
    "Open https://example.com/start?k={} now",
    "το κλειδί μου είναι {}, εντάξει;",
    "密钥{}在这里",
    "It is {}. Keep it.",
]
HIDES = {
    "review": _redact_review_text,
    "support report": _redact_bundle_text,
    "chat and events": redact_secrets,
    "what a person writes": without_private_text,
    "questions and steps": lambda text: _public_text(
        text, kind="text", maximum=10_000, raw_maximum=10_000
    ),
    "provider records": _redact_string,
}


@pytest.mark.parametrize("hide", HIDES.values(), ids=HIDES)
@pytest.mark.parametrize("key", KEYS.values(), ids=KEYS)
@pytest.mark.parametrize("text", TEXTS)
def test_no_part_of_a_key_is_left(hide, key: str, text: str) -> None:
    hidden = hide(text.format(key))
    pieces = {key[at : at + 8] for at in range(len(key) - 7)}
    assert not [piece for piece in pieces if piece in hidden]


@pytest.mark.parametrize("hide", HIDES.values(), ids=HIDES)
def test_a_key_that_was_cut_short_is_hidden_as_far_as_it_goes(hide) -> None:
    key = KEYS["long signature"]
    for length in (60, 120, len(key) - 5):
        assert key[12:40] not in hide(f"remote: {key[:length]}")


@pytest.mark.parametrize("hide", HIDES.values(), ids=HIDES)
@pytest.mark.parametrize(
    "text",
    [
        "ghs_report_final_version_for_everybody.xlsx",
        "def ghs_parse_installation_answer(value): ...",
        "Das Paket ghu_eyJ ist kein Schlüssel.",
        "Η εντολή gho_status_of_every_repository δείχνει τα πάντα",
    ],
)
def test_names_that_only_begin_alike_stay_readable(hide, text: str) -> None:
    assert hide(text) == text


@pytest.mark.parametrize("hide", HIDES.values(), ids=HIDES)
def test_a_sentence_goes_on_behind_a_key(hide) -> None:
    assert hide(f"It is {KEYS['short signature']}. Keep it.").endswith(". Keep it.")


@pytest.mark.parametrize("run", ["ghs_", "ghs_1_", "ghs_1_eyJ", "ghs_1" + "_eyJaaaaaaaa.", "a_eyJ"])
def test_a_long_run_of_beginnings_is_read_fast(run: str) -> None:
    began = time.monotonic()
    for hide in (_redact_review_text, _redact_bundle_text, _redact_string):
        hide(run * (200_000 // len(run)))
    assert time.monotonic() - began < 20
