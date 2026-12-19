from __future__ import annotations

import copy

import pytest

from alysis_code.llm.openai_responses import _responses_tool_from_chat_tool


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("strict", [None, False, True])
def test_responses_preserves_optional_arguments_and_explicit_strict_choice(wrapped, strict):
    function = {
        "name": "observe",
        "parameters": {
            "type": "object",
            "properties": {"cursor": {"type": "string"}},
            "additionalProperties": False,
        },
    }
    if strict is not None:
        function["strict"] = strict
    source = (
        {"type": "function", "function": function} if wrapped else {"type": "function", **function}
    )
    original = copy.deepcopy(source)
    mapped = _responses_tool_from_chat_tool(source)
    assert mapped["strict"] is (False if strict is None else strict)
    assert mapped["parameters"] == function["parameters"]
    assert source == original
