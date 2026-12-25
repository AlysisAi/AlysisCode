"""Tool calls from compatible servers that leave out or reuse the fields naming a call.

Local and self-hosted servers differ in how they send ``tool_calls``: without ``index`` in a
stream, with every parallel call under index 0, without ``id``, or with the arguments as an
object. Each call must reach the tool whole and once.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from alysis_code.llm.openai_compat import OpenAICompatClient

_FIRST = {"path": "Αναφορά.md"}
_SECOND = {"path": "報告.md"}


def _call(arguments: Any, *, name: str = "fs_read", **fields: Any) -> dict[str, Any]:
    if isinstance(arguments, dict):
        arguments = json.dumps(arguments, ensure_ascii=False)
    return {**fields, "type": "function", "function": {"name": name, "arguments": arguments}}


def _chat(body: str, *, stream: bool) -> Any:
    content_type = "text/event-stream" if stream else "application/json"
    client = OpenAICompatClient(
        base_url="https://llm.example.test/v1",
        api_key="test",
        model="some-model",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, headers={"content-type": content_type}, content=body.encode()
            )
        ),
    )
    return client.chat(messages=[{"role": "user", "content": "Διάβασέ τα"}], stream=stream)


def _stream(*deltas: list[dict[str, Any]]) -> Any:
    events = [{"choices": [{"index": 0, "delta": {"tool_calls": calls}}]} for calls in deltas]
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events) + "data: [DONE]\n\n"
    return _chat(body, stream=True)


def _seen(response: Any) -> list[tuple[str, dict[str, Any]]]:
    return [(call.name, call.arguments) for call in response.tool_calls]


_BOTH = [("fs_read", _FIRST), ("fs_read", _SECOND)]


@pytest.mark.parametrize(
    "deltas",
    [
        pytest.param([[_call(_FIRST, id="a"), _call(_SECOND, id="b")]], id="no-index"),
        pytest.param([[_call(_FIRST, id="a")], [_call(_SECOND, id="b")]], id="no-index-apart"),
        pytest.param([[_call(_FIRST), _call(_SECOND)]], id="no-index-no-id"),
        pytest.param(
            [[_call(_FIRST, index=0, id="a")], [_call(_SECOND, index=0, id="b")]],
            id="every-index-zero",
        ),
        pytest.param(
            [[_call(_SECOND, index=1, id="b")], [_call(_FIRST, index=0, id="a")]],
            id="indexes-out-of-order",
        ),
    ],
)
def test_parallel_streamed_calls_are_told_apart(deltas: list[list[dict[str, Any]]]) -> None:
    response = _stream(*deltas)

    assert _seen(response) == _BOTH
    assert len({call.id for call in response.tool_calls}) == 2


def test_fragments_without_an_index_join_the_call_they_continue() -> None:
    first, second = (json.dumps(value, ensure_ascii=False) for value in (_FIRST, _SECOND))
    response = _stream(
        [_call("", id="a")],
        [{"function": {"arguments": first[:7]}}],
        [{"function": {"arguments": first[7:]}}],
        [_call(second[:5], id="b")],
        [{"id": "b", "function": {"arguments": second[5:]}}],
    )
    assert _seen(response) == _BOTH


def test_a_new_id_on_an_unfinished_call_does_not_split_it() -> None:
    whole = json.dumps(_FIRST)
    response = _stream(
        [_call(whole[:5], index=0, id="a")],
        [_call(whole[5:], index=0, id="b")],
    )
    assert _seen(response) == [("fs_read", _FIRST)]


@pytest.mark.parametrize("stream", [True, False])
def test_arguments_sent_as_an_object_are_kept(stream: bool) -> None:
    call = {"id": "a", "index": 0, "function": {"name": "fs_read", "arguments": _FIRST}}
    if stream:
        response = _stream([call])
    else:
        message = {"message": {"role": "assistant", "tool_calls": [call]}}
        response = _chat(json.dumps({"choices": [message]}), stream=False)
    assert _seen(response) == [("fs_read", _FIRST)]


@pytest.mark.parametrize("stream", [True, False])
@pytest.mark.parametrize("fields", [{}, {"id": None}, {"id": ""}], ids=["missing", "null", "blank"])
def test_calls_without_an_id_run_under_ids_that_never_repeat(
    fields: dict[str, Any], stream: bool
) -> None:
    ids: list[Any] = []
    for _step in range(2):
        calls = [_call(_FIRST, index=0, **fields), _call(_SECOND, index=1, **fields)]
        if stream:
            response = _stream(calls)
        else:
            message = {"message": {"role": "assistant", "tool_calls": calls}}
            response = _chat(json.dumps({"choices": [message]}), stream=False)
        assert _seen(response) == _BOTH
        ids += [call.id for call in response.tool_calls]
    assert all(isinstance(call_id, str) and call_id for call_id in ids)
    assert len(set(ids)) == 4
