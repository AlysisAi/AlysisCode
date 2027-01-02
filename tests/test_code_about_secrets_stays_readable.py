"""Hiding secrets must not garble what is none: program code, versions, people's jobs."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.ide.management_common import _redact_payload
from alysis_code.ide.protocol import redact_secrets

# The app hides secrets by the same rule and is held to the same texts (``redactText``).
# Texts that look like real keys stand there in pieces, so that no scan for keys stops at them.
TEXTS = json.loads(
    (Path(__file__).parent / "fixtures" / "texts_about_secrets.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("text", TEXTS["readable"])
def test_what_is_no_secret_stays_readable(text: str) -> None:
    assert redact_secrets(text) == text
    assert _redact_payload(text) == text


@pytest.mark.parametrize(
    ("text", "secret"),
    [("".join(case["text"]), "".join(case["secret"])) for case in TEXTS["hidden"]],
)
def test_a_secret_stays_hidden(text: str, secret: str) -> None:
    assert secret not in redact_secrets(text)
    assert secret not in _redact_payload(text)


def test_an_answer_with_code_reaches_the_app_as_written() -> None:
    sent: list[dict] = []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="session-1", job_id="job-1"), emit=sent.append
    )
    answer = "Setz `max_tokens = 100`.\n```python\npassword = getpass.getpass()\n```\n"
    surface.on_assistant_message_done(answer + "Passwort: password=hunter2")
    assert sent[-1]["payload"]["text"] == answer + "Passwort: password=<redacted>"


@pytest.mark.parametrize(
    "text",
    [
        "token = " + "a." * 100_000,
        "token = " + "a" * 200_000,
        "token = a.b(" + "c, " * 70_000,
        "token = a.b(" + "7" * 200_000,
        'token="' * 30_000,
        '"password": "' * 30_000,
        "\\" * 100_000 + '"password"',
        "password = a || " * 20_000,
        "password = " + " " * 200_000,
    ],
)
def test_a_long_run_is_read_quickly(text: str) -> None:
    started = time.process_time()
    redact_secrets(text)
    assert time.process_time() - started < 2


@pytest.mark.parametrize(
    "settings", [{"password": 'Été "d’azur"', "port": 1}, {"db_pwd": 48213377}]
)
def test_settings_written_as_json_can_still_be_read(settings: dict) -> None:
    once = json.dumps(settings, ensure_ascii=False)
    hidden = {**settings, next(iter(settings)): "<redacted>"}
    assert json.loads(redact_secrets(once)) == hidden
    assert json.loads(json.loads(redact_secrets(json.dumps(once)))) == hidden
