"""chat.send's host_context: text a host added to the person's message, bounded and kept apart."""

from __future__ import annotations

import pytest

from alysis_code.ide.host_context import (
    HOST_CONTEXT_OPENING,
    MAX_HOST_CONTEXT_CHARS,
    MAX_HOST_CONTEXT_PARTS,
    HostContextError,
    host_context_message,
    host_context_param,
)


def test_host_context_is_a_list_of_text_parts_without_empty_ones() -> None:
    assert host_context_param(None) == []
    assert host_context_param(["Ώρα: 06:10", "  ", "Recalled: …"]) == ["Ώρα: 06:10", "Recalled: …"]


@pytest.mark.parametrize(
    "value",
    [
        "one string",
        [1, 2],
        ["x"] * (MAX_HOST_CONTEXT_PARTS + 1),
        ["x" * (MAX_HOST_CONTEXT_CHARS + 1)],
    ],
    ids=["not-a-list", "not-text", "too-many", "too-long"],
)
def test_unusable_host_context_is_refused(value) -> None:
    with pytest.raises(HostContextError):
        host_context_param(value)


def test_a_host_can_tell_that_this_engine_takes_the_field() -> None:
    from alysis_code.ide.health import capabilities_payload

    feature = capabilities_payload()["features"]["host_context"]
    assert (feature["version"], feature["field"]) == (1, "host_context")
    assert feature["max_parts"] == MAX_HOST_CONTEXT_PARTS
    assert host_context_param(["x" * (feature["max_chars"])])


def test_the_model_reads_host_context_under_a_line_saying_what_it_is() -> None:
    assert host_context_message([]) == ""
    message = host_context_message(["Current time: 06:10", "Recalled: n,prime"])
    assert message.startswith(HOST_CONTEXT_OPENING)
    assert message.endswith("Current time: 06:10\n\nRecalled: n,prime")
