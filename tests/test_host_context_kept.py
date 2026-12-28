"""What a host adds to a message: the parts it lets stay are kept where they were sent, the rest
goes after the conversation, so each new message's request starts as the last one did."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import httpx

from alysis_code.config import AppConfig
from alysis_code.ide.host_context import (
    HOST_CONTEXT_OPENING,
    drop_outdated_context,
    host_context_message,
    kept_context_digests,
    kept_turn_context,
)
from alysis_code.llm.metadata import REQUEST_CONTEXT_MESSAGE_KEY
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.types import LLMResponse
from alysis_code.runtime_kind import RuntimeKind
from alysis_code.session_reopen import reopen_session
from alysis_code.surface import NoopSurface


class _Client:
    temperature = 0.2

    def __init__(self, replies: list[str]) -> None:
        self.model = "model-a"
        self.replies = list(replies)
        self.requests: list[list[dict]] = []

    def chat(self, *, messages, **_kwargs):
        self.requests.append(json.loads(json.dumps(messages)))
        return LLMResponse(content=self.replies.pop(0), tool_calls=[], raw={})


def _session(root: Path, client: _Client):
    from alysis_code.agent.session import create_session

    # The conversation's log is kept beside the folder, as the app keeps it: a log folder inside
    # would change what the folder holds between the first session and the reopened one.
    workspace = root / "work"
    workspace.mkdir(exist_ok=True)
    with patch("alysis_code.agent.session._make_session_llm_client", return_value=client):
        return create_session(
            cfg=AppConfig(
                model=client.model, stream=False, routing_mode="code_only", skills_enabled=False
            ),
            root=workspace,
            mode="readonly",
            yes=False,
            max_steps=4,
            no_log=False,
            surface=NoopSurface(),
            runtime_kind=RuntimeKind.INTERACTIVE_CHAT,
            non_interactive=True,
            verification_enabled=False,
            subagents_enabled=False,
            api_key_override="test-key",
            session_log_dir_override=root / "sessions",
            session_id_override="owl-kept",
        )


def _turn(session, message: str, *, time: str, kept: list[str], after: list[str]) -> None:
    """A message as the bridge hands it over (ide/stdio_bridge.py)."""
    session.turn_context_after = host_context_message(after) or None
    if drop_outdated_context(session.messages, kept):
        session.store.append("turn_context_dropped", {})
    session.kept_turn_context = kept_turn_context(
        kept, kept_context_digests(session.messages), [time]
    )
    assert session.run_turn(message) == 0


def _index(request: list[dict], content: str) -> int:
    return next(i for i, m in enumerate(request) if m["role"] == "user" and m["content"] == content)


def _text(request: list[dict]) -> str:
    return "\n".join(str(m.get("content") or "") for m in request)


SETTINGS = '{"reference": "soul", "text": "Μιλάει σύντομα και ευγενικά."}'
FIRST = "Φτιάξε μια λίστα με τους πρώτους αριθμούς."
SECOND = "次に、合計を教えてください。"
NOTE_ONE = "Saved note for this message: the door code is 4417"
NOTE_TWO = "Saved note for this message: the client is Ωμέγα ΑΕ"


def test_the_next_message_starts_its_request_with_everything_the_last_one_sent(
    tmp_path: Path,
) -> None:
    client = _Client(["2, 3, 5, 7", "17"])
    session = _session(tmp_path, client)
    try:
        _turn(session, FIRST, time="Ώρα: 06:10", kept=[SETTINGS], after=[NOTE_ONE])
        _turn(session, SECOND, time="Ώρα: 06:12", kept=[SETTINGS], after=[NOTE_TWO])
        log = Path(session.store.path).read_text(encoding="utf-8")
        history = _text(session.messages)
    finally:
        session.close()

    first, second = client.requests
    asked = _index(first, FIRST)
    # Everything up to the person's first message, and that message, start the next request.
    assert second[: asked + 1] == first[: asked + 1]
    assert second[asked + 1] == {"role": "assistant", "content": "2, 3, 5, 7"}
    # What stays came before the message it was sent with; the rest came after it.
    assert "Ώρα: 06:10" in first[asked - 1]["content"] and SETTINGS in first[asked - 1]["content"]
    assert any(NOTE_ONE in str(m["content"]) for m in first[asked + 1 :])
    # The next message's added context names the settings it already holds instead of
    # repeating them. What follows the person's message says it is not theirs.
    later = _index(second, SECOND)
    assert _text(second).count("Μιλάει σύντομα") == 1
    assert "Ώρα: 06:12" in second[later - 1]["content"]
    assert second[later + 1] == {
        "role": "user",
        "content": "\n\n".join([HOST_CONTEXT_OPENING, NOTE_TWO]),
        REQUEST_CONTEXT_MESSAGE_KEY: True,
    }
    # Notes sent after the conversation are never kept, nor written to the session log.
    assert NOTE_ONE not in _text(second)
    for note in (NOTE_ONE, NOTE_TWO):
        assert note not in history
        assert note not in log


def test_a_reopened_conversation_has_the_kept_context_where_it_was_sent(tmp_path: Path) -> None:
    client = _Client(["2, 3, 5, 7", "17"])
    live = _session(tmp_path, client)
    try:
        _turn(live, FIRST, time="Ώρα: 06:10", kept=[SETTINGS], after=[NOTE_ONE])
        _turn(live, SECOND, time="Ώρα: 06:12", kept=[SETTINGS], after=[NOTE_TWO])
    finally:
        live.close()

    again = _Client(["Ναι."])
    reopened = _session(tmp_path, again)
    try:
        reopen_session(reopened)
        _turn(reopened, "Ευχαριστώ!", time="Ώρα: 06:20", kept=[SETTINGS], after=[])
    finally:
        reopened.close()

    second = client.requests[-1]
    (third,) = again.requests
    asked = _index(second, SECOND)
    assert third[: asked + 1] == second[: asked + 1]
    assert third[asked + 1] == {"role": "assistant", "content": "17"}
    assert NOTE_ONE not in _text(third) and NOTE_TWO not in _text(third)
    assert _text(third).count("Μιλάει σύντομα") == 1


def test_what_no_longer_holds_goes_and_stays_gone_when_the_conversation_is_reopened(
    tmp_path: Path,
) -> None:
    second_reference = '{"reference": "prices", "text": "料金は毎月変わります。"}'
    client = _Client(["2, 3, 5, 7", "17", "28"])
    live = _session(tmp_path, client)
    try:
        _turn(live, FIRST, time="Ώρα: 06:10", kept=[SETTINGS, second_reference], after=[])
        _turn(live, SECOND, time="Ώρα: 06:12", kept=[SETTINGS], after=[])
        _turn(live, "¿Y 11?", time="Ώρα: 06:14", kept=[SETTINGS], after=[])
    finally:
        live.close()
    again = _Client(["Ναι."])
    reopened = _session(tmp_path, again)
    try:
        reopen_session(reopened)
        _turn(reopened, "Ευχαριστώ!", time="Ώρα: 06:20", kept=[SETTINGS], after=[])
    finally:
        reopened.close()

    first, *later = [*client.requests, *again.requests]
    assert "料金" in _text(first)
    for request in later:
        # The person took the reference away: no request says it any more, and what still holds
        # is said once.
        assert "料金" not in _text(request) and "06:10" not in _text(request)
        assert _text(request).count("Μιλάει σύντομα") == 1
    third, fourth = later[1:]
    asked = _index(third, "¿Y 11?")
    assert fourth[: asked + 1] == third[: asked + 1]


def test_without_the_split_added_context_stays_a_per_message_note(tmp_path: Path) -> None:
    client = _Client(["ok", "ok"])
    session = _session(tmp_path, client)
    try:
        for message, clock in ((FIRST, "Ώρα: 06:10"), (SECOND, "Ώρα: 06:12")):
            session.turn_context_after = None
            session.kept_turn_context = None
            assert session.run_turn(message, ephemeral_user_messages=[clock]) == 0
        history = _text(session.messages)
    finally:
        session.close()

    first, second = client.requests
    asked = _index(first, FIRST)
    assert first[asked - 1]["content"] == "Ώρα: 06:10"
    assert "Ώρα: 06:10" not in _text(second)
    assert "Ώρα" not in history


def _responses_inputs(requests: list[list[dict]]) -> list[list[dict]]:
    """What a Responses API provider receives for each of the engine's requests."""
    sent: list[list[dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["input"])
        return httpx.Response(
            200,
            json={
                "id": f"resp_{len(sent)}",
                "status": "completed",
                "output": [
                    {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "ok"}],
                    }
                ],
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        )

    client = OpenAIResponsesClient(
        base_url="https://api.openai.com/v1",
        api_key="test-key",
        model="model-b",
        transport=httpx.MockTransport(handler),
    )
    for request in requests:
        client.chat(messages=request, stream=False)
    return sent


def _cache_ending(items: list[dict]) -> int:
    """Where the Responses API ends its cache: the latest user message or tool result."""
    return max(
        i
        for i, item in enumerate(items)
        if item.get("role") == "user" or item.get("type") == "function_call_output"
    )


def test_on_the_responses_wire_the_conversation_not_the_added_context_ends_the_cache(
    tmp_path: Path,
) -> None:
    client = _Client(["2, 3, 5, 7", "17"])
    session = _session(tmp_path, client)
    try:
        _turn(session, FIRST, time="Ώρα: 06:10", kept=[SETTINGS], after=[NOTE_ONE])
        _turn(session, SECOND, time="Ώρα: 06:12", kept=[SETTINGS], after=[NOTE_TWO])
    finally:
        session.close()

    first, second = _responses_inputs(client.requests)
    for items, message, note in ((first, FIRST, NOTE_ONE), (second, SECOND, NOTE_TWO)):
        # The person's message is the latest user message; the note for this message alone
        # follows it in another role, so it never becomes where the cache ends.
        ending = _cache_ending(items)
        assert message in json.dumps(items[ending], ensure_ascii=False)
        (added,) = [item for item in items if note in json.dumps(item, ensure_ascii=False)]
        assert added["role"] == "developer" and items.index(added) > ending
    # The next request still holds everything up to where the last one ended its cache.
    ending = _cache_ending(first)
    assert second[: ending + 1] == first[: ending + 1]


def test_on_the_responses_wire_each_step_of_an_answer_reads_the_last_steps_cache() -> None:
    from alysis_code.agent.llm_calls import _request_messages_with_volatile_suffix

    asked = {"role": "user", "content": "¿Cuánto cuesta un billete a Valencia?"}
    history = [{"role": "system", "content": "You are an owl."}, asked]
    calls = []
    for step in range(3):
        if step:
            call_id = f"call_{step}"
            history += [
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {"name": "web_search", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": call_id, "content": f"resultado {step}"},
            ]
        calls.append(
            _request_messages_with_volatile_suffix(
                messages=list(history),
                trailing_user_contexts=(f"[Added by the app] Ώρα: 06:1{step}",),
                turn_system_prompts=("Answer in the person's language.",),
                turn_request=asked,
            )
        )
    sent = _responses_inputs(calls)
    for before, after in zip(sent, sent[1:], strict=False):
        ending = _cache_ending(before)
        assert after[: ending + 1] == before[: ending + 1]
    assert sent[-1][_cache_ending(sent[-1])]["type"] == "function_call_output"
