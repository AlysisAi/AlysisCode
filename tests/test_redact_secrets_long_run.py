"""A long run of dotted names is searched for secrets in a short time."""

from __future__ import annotations

import time

from alysis_code.ide.protocol import redact_secrets


def test_a_long_dotted_run_is_searched_quickly() -> None:
    text = "a." * 6000
    started = time.perf_counter()
    assert redact_secrets(text) == text
    assert time.perf_counter() - started < 1.0
    assert redact_secrets("db.password = hunter2hunter2") == "db.password = <redacted>"
    assert redact_secrets("a.b.API_KEY.c: abcdef123456, next") == "a.b.API_KEY.c: <redacted>, next"
