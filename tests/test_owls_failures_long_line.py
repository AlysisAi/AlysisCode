"""A long line of unfinished record starts is checked in a short time."""

from __future__ import annotations

import time

from alysis_code.owls_failures import diagnostic_record, quotes_record, says_more


def test_a_long_line_of_unfinished_traceback_starts_is_read_quickly() -> None:
    text = "traceback (" * 6000
    started = time.perf_counter()
    assert quotes_record(text) is False
    assert says_more(text) is True
    assert diagnostic_record(text, authored=True) is False
    assert time.perf_counter() - started < 1.0
    record = "Traceback (most recent call last):"
    assert quotes_record(record) is True
    assert says_more(record) is False
    assert says_more(f"It failed.\n{record}") is True
