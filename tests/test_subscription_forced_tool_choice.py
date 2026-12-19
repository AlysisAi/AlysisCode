"""Subscription wire regressions; fake credentials and HTTP, no live provider or apps."""

from __future__ import annotations

import copy

import pytest

from alysis_code.provider_auth.base import ProviderAuthError
from alysis_code.provider_auth.openai_codex import OpenAICodexSubscriptionAuth


def _function(name):
    return {"type": "function", "name": name, "parameters": {"type": "object"}}


@pytest.mark.parametrize("name", ["read_file", "list_files", "fs_write", "web_fetch"])
def test_forced_subscription_function_has_one_callable_in_its_original_namespace(name):
    original = {
        "tools": [_function(name), _function("unrelated"), {"type": "web_search"}],
        "tool_choice": {"type": "function", "name": name},
        "parallel_tool_calls": True,
    }
    before = copy.deepcopy(original)
    adapter = OpenAICodexSubscriptionAuth()
    result = adapter.adapt_responses_payload(original)
    assert result["tool_choice"] == "required"
    assert result["parallel_tool_calls"] is False
    assert len(result["tools"]) == 1
    assert result["tools"][0]["name"] == "alysis"
    assert [t["name"] for t in result["tools"][0]["tools"]] == [name]
    assert original == before
    assert adapter.adapt_responses_payload(result) == result


def test_explicit_namespace_is_preserved_and_custom_tool_choice_is_narrowed():
    chosen = {"type": "custom", "name": "edit", "format": {"type": "text"}}
    result = OpenAICodexSubscriptionAuth().adapt_responses_payload(
        {
            "tools": [
                {
                    "type": "namespace",
                    "name": "edits",
                    "description": "Editor",
                    "tools": [chosen, _function("read")],
                },
                _function("other"),
            ],
            "tool_choice": {"type": "custom", "name": "edit", "namespace": "edits"},
        }
    )
    assert result["tools"] == [
        {"type": "namespace", "name": "edits", "description": "Editor", "tools": [chosen]}
    ]
    assert result["tool_choice"] == "required"
    assert result["parallel_tool_calls"] is False


@pytest.mark.parametrize(
    "tools",
    [
        [],
        [_function("other")],
        [
            _function("fs_write"),
            {"type": "namespace", "name": "other", "tools": [_function("fs_write")]},
        ],
    ],
)
def test_missing_or_ambiguous_forced_tool_fails_before_sending_a_request(tools):
    with pytest.raises(ProviderAuthError, match="not uniquely available"):
        OpenAICodexSubscriptionAuth().adapt_responses_payload(
            {
                "tools": tools,
                "tool_choice": {"type": "function", "name": "fs_write"},
            }
        )


@pytest.mark.parametrize("choice", [None, "auto", "none", "required", {"type": "web_search"}])
def test_other_tool_choices_keep_the_available_tools(choice):
    result = OpenAICodexSubscriptionAuth().adapt_responses_payload(
        {
            "tools": [
                _function("fs_write"),
                _function("fs_read"),
                {"type": "web_search"},
            ],
            "tool_choice": choice,
        }
    )
    assert result["tool_choice"] == choice
    assert len(result["tools"]) == 2
    assert len(result["tools"][1]["tools"]) == 2
