"""A password, code, key or card number the person wrote, hidden for good by their owl's host:
the engine's copies of the conversation lose the same words."""

from __future__ import annotations

import html
import json
import os
import sqlite3
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from alysis_code import hidden_words
from alysis_code.agent.owl_source_content import owl_source
from alysis_code.agent.tool_definition import ToolDef
from alysis_code.agent_loop import create_session
from alysis_code.bots.owl_system import OwlProfile, owl_system_prompt
from alysis_code.config import AppConfig
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.llm.metadata import PROVIDER_METADATA_KEY
from alysis_code.llm.openai_compat import LLMResponse
from alysis_code.llm.types import ToolCall
from alysis_code.session_store import SessionStore, read_session_events

SECRET = 'Kalimera-Ωmega7!"\\'
OTHER = "zebracornflake9147"
HIDE = "mcp__agents__hide_secret"
# A picture whose encoded bytes hold "1234" and "2026" by chance.
PICTURE = "data:image/png;base64,iVBORw0KGgo+1234+AAAA/2026/user/text=="


def _store(tmp_path: Path) -> SessionStore:
    return SessionStore(
        sessions_dir=tmp_path / "sessions",
        session_id="acp-hidden",
        enabled=True,
        cwd=str(tmp_path),
        repo_root=str(tmp_path),
    )


def _holds(text: str, value: str) -> bool:
    return any(form in text for form in hidden_words.forms_of(value))


def test_every_spelling_of_the_words_is_found_longest_first():
    forms = hidden_words.forms_of(SECRET)
    once = json.dumps(SECRET)[1:-1]
    assert {
        SECRET,
        once,
        json.dumps(SECRET, ensure_ascii=False)[1:-1],
        json.dumps(once)[1:-1],
    } <= set(forms)
    assert list(forms) == sorted(forms, key=lambda form: (-len(form), form))
    assert hidden_words.spoken_forms("abc") == ()
    assert hidden_words.spoken_forms(42) == ()
    assert set(hidden_words.forms_of(OTHER)) <= set(hidden_words.spoken_forms(f"  {OTHER} "))


def test_provider_state_that_holds_the_words_is_left_out_and_other_state_kept():
    forms = hidden_words.forms_of(SECRET)
    signed = {"anthropic_messages": {"thinking": f"they gave {SECRET}", "signature": "sig"}}
    untouched = {"openai_responses": {"reasoning": "encrypted"}}
    messages = [
        {"role": "user", "content": [{"type": "text", "text": f"password {SECRET}"}]},
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "h", "name": HIDE, "arguments": json.dumps({"text": SECRET})}],
            PROVIDER_METADATA_KEY: signed,
        },
        {"role": "assistant", "content": "Done.", PROVIDER_METADATA_KEY: untouched},
    ]
    out = [hidden_words.masked(message, forms) for message in messages]
    assert out[0]["content"][0]["text"] == f"password {hidden_words.MASK}"
    assert PROVIDER_METADATA_KEY not in out[1]
    assert json.loads(out[1]["tool_calls"][0]["arguments"]) == {"text": hidden_words.MASK}
    # A message without the words is the same object, provider state and all.
    assert out[2] is messages[2]
    assert not _holds(json.dumps(out, ensure_ascii=False), SECRET)


def test_the_session_log_loses_the_words_now_and_in_every_later_record(tmp_path):
    store = _store(tmp_path)
    store.append("user_message", {"role": "user", "content": f"my password is {SECRET}"})
    store.append(
        "assistant_message",
        {
            "role": "assistant",
            "content": "",
            PROVIDER_METADATA_KEY: {"anthropic_messages": {"thinking": f"use {SECRET}"}},
        },
    )
    store.append("user_message", {"role": "user", "content": OTHER})
    os.chmod(store.path, 0o600)
    rights = stat.S_IMODE(store.path.stat().st_mode)  # Windows knows no others than read-only
    assert rights == 0o600 or os.name == "nt"
    before = store.path.read_text(encoding="utf-8")
    assert _holds(before, SECRET)

    assert store.hide_words(hidden_words.forms_of(SECRET)) is True
    store.append("tool_result", {"content": f"typed {SECRET}"})
    store.close()

    text = store.path.read_text(encoding="utf-8")
    assert not _holds(text, SECRET)
    assert OTHER in text
    assert stat.S_IMODE(store.path.stat().st_mode) == rights
    events = list(read_session_events(store.path))
    assert [event["type"] for event in events] == [
        "user_message",
        "assistant_message",
        "user_message",
        "tool_result",
    ]
    assert events[0]["payload"]["content"] == f"my password is {hidden_words.MASK}"
    assert PROVIDER_METADATA_KEY not in events[1]["payload"]
    assert not any(
        _holds(json.dumps(event, ensure_ascii=False), SECRET) for event in store.events_snapshot()
    )


def test_files_beside_the_log_lose_the_words_and_pictures_are_left_alone(tmp_path):
    root = tmp_path / "artifacts"
    (root / "tool-results").mkdir(parents=True)
    result = root / "tool-results" / "r1.json"
    result.write_text(json.dumps({"output": f"page says {SECRET}"}), encoding="utf-8")
    chunk = root / "history.jsonl"
    chunk.write_text(json.dumps({"content": SECRET}, ensure_ascii=True) + "\n", encoding="utf-8")
    picture = root / "shot.png"
    picture.write_bytes(b"\x89PNG\xff\xfe" + SECRET.encode("utf-8"))
    forms = hidden_words.forms_of(SECRET)

    assert hidden_words.hide_in_files(root, forms) is True
    assert not _holds(result.read_text(encoding="utf-8"), SECRET)
    assert not _holds(chunk.read_text(encoding="utf-8"), SECRET)
    assert picture.read_bytes().endswith(SECRET.encode("utf-8"))


def _hide_tool(seen: list[dict]):
    def run(arguments):
        seen.append(arguments)
        return {
            "server_id": "agents",
            "tool_name": "hide_secret",
            "is_error": False,
            "content": "Hidden.",
        }

    return ToolDef(
        HIDE,
        "Hide a password the person wrote.",
        {"type": "object", "properties": {"text": {"type": "string"}}},
        run,
        {
            "tool_type": "mcp",
            "mcp_server_id": "agents",
            "schema_up_front": True,
            "host_mcp_tool": "hide_secret",
        },
    )


@pytest.mark.parametrize(
    ("message", "reply", "next_message"),
    [
        (f"Do my lesson. My password is {SECRET}", "I hid it. Changing it is safest.", "Thanks"),
        (
            f"Κάνε το μάθημα. Ο κωδικός μου είναι {SECRET}",
            "Τον έκρυψα. Καλύτερα να τον αλλάξεις.",
            "Ευχαριστώ",
        ),
    ],
)
def test_an_owl_turn_that_hides_the_words_leaves_them_nowhere_in_the_engine(
    tmp_path, message, reply, next_message
):
    events: list[dict] = []
    seen: list[dict] = []
    surface = ProtocolEventSurface(
        context=EventContext(session_id="test", job_id="job"), emit=events.append, stream_reset=True
    )
    profile = OwlProfile("main", "Alysis Owl", general_assistant=True)
    session = create_session(
        cfg=AppConfig(
            model="test-model",
            routing_mode="code_only",
            stream=False,
            session_log_dir=str(tmp_path / "sessions"),
        ).for_owl(),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=4,
        no_log=False,
        api_key_override="fixture",
        verification_enabled=False,
        trusted_system_prompt_override=owl_system_prompt(profile),
        surface=surface,
    )
    calls = iter([ToolCall(id="hide", name=HIDE, arguments={"text": SECRET})])
    sent: list[str] = []

    def chat(**kwargs):
        sent.append(json.dumps(kwargs.get("messages"), ensure_ascii=False, default=str))
        call = next(calls, None)
        return LLMResponse(content="" if call else reply, tool_calls=[call] if call else [], raw={})

    try:
        session.client = SimpleNamespace(model="test-model", temperature=0.1, chat=chat)
        session.owl_profile = profile
        session.reply_check_enabled = False
        session.owl_turn_updates = True
        session.tools[HIDE] = _hide_tool(seen)
        assert session.run_turn(message) == 0
        log = Path(session.store.path)
        after_turn = json.dumps(session.messages, ensure_ascii=False, default=str)
        # The next turn's request carries no trace of them.
        calls = iter([])
        assert session.run_turn(next_message) == 0
    finally:
        session.close()

    assert seen == [{"text": SECRET}]
    # Inside the turn the provider saw what it had already been sent; nothing after it does.
    assert _holds(sent[0], SECRET)
    assert not _holds(sent[-1], SECRET)
    assert not _holds(after_turn, SECRET)
    assert hidden_words.MASK in after_turn
    assert not _holds(log.read_text(encoding="utf-8"), SECRET)
    for path in Path(session.store.session_artifact_root).rglob("*"):
        if path.is_file():
            assert not _holds(path.read_bytes().decode("utf-8", "replace"), SECRET), path


def test_a_same_name_tool_of_another_server_hides_nothing(tmp_path):
    from alysis_code.person_request import hides_persons_words

    assert hides_persons_words("agents", "hide_secret", host=True)
    assert not hides_persons_words("agents", "hide_secret", host=False)
    assert not hides_persons_words("agents-2", "hide_secret", host=True)
    assert not hides_persons_words("agents", "request_sign_in", host=True)


# A short code turns up by chance inside dates, times, ids and longer numbers, and an everyday
# word can be the very word a record uses for its role or type: what the host hid is masked only
# where someone wrote it, never in what names or times a record.
SHORT_CASES = [
    # (hidden value, a sentence where it stands alone, where it is only part of something else)
    ("2026", "my code is 2026.", "on 2026-12-29 at 10:20 (build 120265, v2026.1)"),
    ("1234", "PIN: 1234", "call_1234abcd, toolu_99_1234, 512345, 1234-5678"),
    ("4821", "κωδικός4821! 验证码4821。", "ταυτότητα ΑΒ48210, 4821.5 ευρώ, call_4821"),
]


@pytest.mark.parametrize(("value", "alone", "inside"), SHORT_CASES)
def test_a_short_code_is_masked_where_it_stands_alone_and_nowhere_else(value, alone, inside):
    forms = hidden_words.spoken_forms(value)
    text = f"{alone} | {inside}"
    out = hidden_words.mask_text(text, forms)
    assert out.endswith(f" | {inside}")
    assert value not in out.split(" | ")[0]
    assert hidden_words.MASK in out
    # A longer value is masked wherever it is: it does not turn up by chance.
    long_forms = hidden_words.spoken_forms("zebra9147")
    assert hidden_words.mask_text("idzebra9147x", long_forms) == f"id{hidden_words.MASK}x"


@pytest.mark.parametrize("value", ["user", "text", "assistant", "2026", "1234"])
def test_the_log_stays_readable_whatever_word_was_hidden(tmp_path, value):
    store = _store(tmp_path)
    store.append("user_message", {"role": "user", "content": f"it is {value} ok"})
    store.append(
        "assistant_message",
        {
            "role": "assistant",
            "content": [{"type": "text", "text": "Hidden."}],
            "tool_calls": [
                {
                    "id": "call_1234abcd",
                    "type": "function",
                    "function": {"name": "user_text", "arguments": "{}"},
                }
            ],
            "created_at": "2026-12-29T10:20:30Z",
        },
    )
    before = list(read_session_events(store.path))
    assert store.hide_words(hidden_words.spoken_forms(value)) is True
    store.append("user_message", {"role": "user", "content": "after", "image": PICTURE})
    store.close()

    events = list(read_session_events(store.path))
    assert [event["type"] for event in events] == [
        "user_message",
        "assistant_message",
        "user_message",
    ]
    # What names, places and times a record stays as it was, in old and later records alike.
    for old, new in zip(before, events[:2], strict=True):
        for field in ("ts", "session_id", "cwd", "repo_root", "event_id"):
            assert new[field] == old[field]
    assert events[2]["ts"] == store.events_snapshot()[2]["ts"]
    assert events[0]["payload"]["role"] == "user"
    reply = events[1]["payload"]
    assert reply["role"] == "assistant" and reply["content"][0]["type"] == "text"
    assert reply["tool_calls"][0]["id"] == "call_1234abcd"
    assert reply["tool_calls"][0]["type"] == "function"
    assert reply["tool_calls"][0]["function"]["name"] == "user_text"
    assert reply["created_at"] == "2026-12-29T10:20:30Z"
    assert events[2]["payload"]["image"] == PICTURE
    # Only what the person wrote loses the word.
    assert events[0]["payload"]["content"] == f"it is {hidden_words.MASK} ok"


def test_a_line_that_holds_the_word_only_by_chance_is_left_byte_for_byte():
    line = json.dumps({"ts": "2026-12-29T10:20:30Z", "text": "Καλημέρα"}, ensure_ascii=False)
    forms = hidden_words.spoken_forms("2026")
    assert hidden_words.masked_line(line + "\n", forms) == line + "\n"
    assert hidden_words.masked_log_text(line, forms) == line


def test_a_prompt_the_bridge_queued_keeps_its_fields_whatever_word_was_hidden(tmp_path):
    from alysis_code.ide.prompt_queue import DurablePromptQueue

    queue = DurablePromptQueue(tmp_path / "queue.sqlite3")
    payload = {
        "sessionId": "chat-a",
        "messageId": "msg_20261234",
        "prompt": [{"type": "text", "text": "my password is text, code 1234"}],
    }
    queue.enqueue(session_id="chat-a", idempotency_key="one", payload=payload)
    for value in ("text", "1234"):
        assert queue.hide_words(session_ids=["chat-a"], forms=hidden_words.spoken_forms(value))
    with sqlite3.connect(tmp_path / "queue.sqlite3") as connection:
        (stored,) = connection.execute("SELECT payload_json FROM prompt_queue_items").fetchone()
    stored = json.loads(stored)
    assert stored["sessionId"] == "chat-a" and stored["messageId"] == "msg_20261234"
    assert stored["prompt"][0]["type"] == "text"
    mask = hidden_words.MASK
    assert stored["prompt"][0]["text"] == f"my password is {mask}, code {mask}"


# A short code the person wrote glued to letters, digits or "_" is still theirs to hide: in their
# own words the exact text always goes, while records keep the apart rule.
GLUED_CODES = [
    ("4821", "my pin is pin4821, the other 4821,9377"),
    ("hunter2", "password hunter2_ for the forum"),
    ("Ωmeg", "κλειδί Ωmega"),
]


@pytest.mark.parametrize(("value", "said"), GLUED_CODES)
def test_the_exact_text_leaves_the_persons_own_words_whatever_it_touches(tmp_path, value, said):
    store = _store(tmp_path)
    store.append("user_message", {"content": said, "display_content": said})
    store.append("assistant_message", {"role": "assistant", "content": f"Noted at run a{value}b."})
    assert store.hide_words(hidden_words.spoken_forms(value)) is True
    store.append("user_message", {"content": f"again {said}"})
    store.close()

    events = list(read_session_events(store.path))
    for event in (events[0], events[2]):
        assert value not in json.dumps(event["payload"], ensure_ascii=False)
        assert hidden_words.MASK in event["payload"]["content"]
    # A record that only holds the text by chance keeps it.
    assert events[1]["payload"]["content"] == f"Noted at run a{value}b."
    assert [event["type"] for event in events] == [
        "user_message",
        "assistant_message",
        "user_message",
    ]
    # The conversation the model is sent loses it too.
    session = SimpleNamespace(
        messages=[{"role": "user", "content": [{"type": "text", "text": said}]}],
        hidden_word_forms=set(hidden_words.spoken_forms(value)),
    )
    hidden_words.forget_in_conversation(session)
    assert session.messages[0]["content"][0]["type"] == "text"
    assert value not in session.messages[0]["content"][0]["text"]


def test_a_prompt_the_person_queued_loses_the_exact_text_whatever_it_touches(tmp_path):
    from alysis_code.ide.prompt_queue import DurablePromptQueue

    queue = DurablePromptQueue(tmp_path / "queue.sqlite3")
    queue.enqueue(
        session_id="chat-a",
        idempotency_key="one",
        payload={"messageId": "msg_14821", "message": "my pin is pin4821"},
    )
    assert queue.hide_words(session_ids=["chat-a"], forms=hidden_words.spoken_forms("4821"))
    with sqlite3.connect(tmp_path / "queue.sqlite3") as connection:
        (stored,) = connection.execute("SELECT payload_json FROM prompt_queue_items").fetchone()
    assert json.loads(stored) == {
        "messageId": "msg_14821",
        "message": f"my pin is pin{hidden_words.MASK}",
    }


# Where the person wrote the code on its own, that is where it goes: their phone number, birth date
# or address that holds it by chance stays whole, in every copy of their words.
WRITTEN_ALONE = [
    ("1234", "PIN 1234", "call me on 6912345678"),
    ("1985", "the code is 1985", "born 1985-03-02 and in 21985"),
    ("anna", "my password is anna", "mail joanna@example.com"),
]


@pytest.mark.parametrize(("value", "alone", "other"), WRITTEN_ALONE)
def test_the_persons_other_words_stay_whole_where_they_also_wrote_the_code_alone(
    tmp_path, value, alone, other
):
    from alysis_code.ide.prompt_queue import DurablePromptQueue

    store = _store(tmp_path)
    for said in (alone, other):
        store.append("user_message", {"content": said, "display_content": said})
    queue = DurablePromptQueue(tmp_path / "queue.sqlite3")
    queue.enqueue(session_id="chat-a", idempotency_key="one", payload={"message": other})
    session = SimpleNamespace(
        store=store,
        messages=[
            {"role": "user", "content": [{"type": "text", "text": said}]} for said in (alone, other)
        ],
        hidden_word_keepers=[lambda forms: queue.hide_words(session_ids=["chat-a"], forms=forms)],
    )
    assert hidden_words.hide(session, value) is True
    store.append("user_message", {"content": f"again {other}"})
    hidden_words.forget_in_conversation(session)
    store.close()

    events = list(read_session_events(store.path))
    assert value not in events[0]["payload"]["content"]
    assert [event["payload"]["content"] for event in events[1:]] == [other, f"again {other}"]
    assert value not in session.messages[0]["content"][0]["text"]
    assert session.messages[1]["content"][0]["text"] == other
    with sqlite3.connect(tmp_path / "queue.sqlite3") as connection:
        (stored,) = connection.execute("SELECT payload_json FROM prompt_queue_items").fetchone()
    assert json.loads(stored) == {"message": other}


@pytest.mark.parametrize(("value", "alone", "other"), WRITTEN_ALONE)
def test_hidden_again_in_a_later_turn_the_persons_other_words_still_stay_whole(
    tmp_path, value, alone, other
):
    store = _store(tmp_path)
    for said in (alone, other):
        store.append("user_message", {"content": said})
    session = SimpleNamespace(
        store=store, messages=[{"role": "user", "content": said} for said in (alone, other)]
    )
    assert hidden_words.hide(session, value) is True
    hidden_words.forget_in_conversation(session)
    # The owl hides it again in a later turn, once nothing holds it on its own any more.
    assert hidden_words.hide(session, value) is True
    hidden_words.forget_in_conversation(session)
    store.append("user_message", {"content": f"again: {value}"})
    session.messages.append({"role": "user", "content": f"again: {value}"})
    assert hidden_words.hide(session, value) is True
    hidden_words.forget_in_conversation(session)
    store.close()

    contents = [event["payload"]["content"] for event in read_session_events(store.path)]
    assert contents == [
        alone.replace(value, hidden_words.MASK),
        other,
        f"again: {hidden_words.MASK}",
    ]
    assert [message["content"] for message in session.messages] == contents


def test_hiding_the_same_code_again_later_leaves_the_persons_other_words_whole(tmp_path):
    """The first hide masks the place where the code stood alone, so the second finds none."""
    from alysis_code.ide.prompt_queue import DurablePromptQueue

    said = "My PIN is 1234, call me on 6912345678"
    whole = f"My PIN is {hidden_words.MASK}, call me on 6912345678"
    queue = DurablePromptQueue(tmp_path / "queue.sqlite3")
    queue.enqueue(session_id="chat-a", idempotency_key="one", payload={"message": said})
    store = _store(tmp_path)
    store.append("user_message", {"content": said})
    session = SimpleNamespace(
        store=store,
        messages=[{"role": "user", "content": said}],
        hidden_word_keepers=[lambda forms: queue.hide_words(session_ids=["chat-a"], forms=forms)],
    )
    for value in ("1234", " 1234", "1234"):
        assert hidden_words.hide(session, value) is True
        hidden_words.forget_in_conversation(session)
        store.append("user_message", {"content": "My other number is 2101234567"})
        session.messages.append({"role": "user", "content": "My other number is 2101234567"})
    store.close()

    contents = [event["payload"]["content"] for event in read_session_events(store.path)]
    assert contents == [whole, *["My other number is 2101234567"] * 3]
    assert [message["content"] for message in session.messages] == contents
    (queued,) = queue.list(session_id="chat-a", limit=5)
    assert queued.payload == {"message": whole}
    # What the code was is written nowhere, not as a checksum either.
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert b"PIN is 1234" not in path.read_bytes()


def test_a_code_the_person_only_ever_glued_still_leaves_every_word_it_touches(tmp_path):
    store = _store(tmp_path)
    store.append("user_message", {"content": "my pin is pin4821"})
    session = SimpleNamespace(
        store=store, messages=[{"role": "user", "content": "my pin is pin4821"}]
    )
    assert hidden_words.hide(session, "4821") is True
    hidden_words.forget_in_conversation(session)
    store.close()
    (event,) = read_session_events(store.path)
    assert event["payload"]["content"] == f"my pin is pin{hidden_words.MASK}"
    assert session.messages[0]["content"] == f"my pin is pin{hidden_words.MASK}"


def test_a_tools_result_and_free_text_fields_are_words_while_what_names_the_record_stays(tmp_path):
    secret = "Kalimera-Ωmega7"
    store = _store(tmp_path)
    store.append(
        "tool_result",
        {
            "name": "read_notes",
            "tool_call_id": "call_1",
            "detail": f"typed {secret}",
            "state": secret,
            "result": {
                "name": secret,
                "path": f"/notes/{secret}.txt",
                "state": secret,
                "detail": secret,
            },
            "content": f"note {secret}",
        },
    )
    assert store.hide_words(hidden_words.spoken_forms(secret)) is True
    store.close()
    (event,) = list(read_session_events(store.path))
    assert secret not in json.dumps(event, ensure_ascii=False)
    assert event["payload"]["name"] == "read_notes" and event["payload"]["tool_call_id"] == "call_1"
    assert event["payload"]["result"]["path"] == f"/notes/{hidden_words.MASK}.txt"


def test_a_log_another_program_reads_for_a_moment_is_still_cleared(tmp_path, monkeypatch):
    """A virus scanner or a backup: Windows refuses the rename while it has the file open."""
    store = _store(tmp_path)
    store.append("user_message", {"content": f"my password is {SECRET}"})
    rename, tries = os.replace, []

    def held(source, target):
        tries.append(target)
        if len(tries) < 3:
            error = PermissionError("in use")
            error.winerror = 32
            raise error
        rename(source, target)

    monkeypatch.setattr(os, "replace", held)
    assert store.hide_words(hidden_words.spoken_forms(SECRET)) is True
    store.close()
    assert len(tries) == 3
    assert not _holds(store.path.read_text(encoding="utf-8"), SECRET)


def _session(tmp_path, **options):
    return create_session(
        cfg=AppConfig(
            model="test-model",
            routing_mode="code_only",
            stream=False,
            session_log_dir=str(tmp_path / "sessions"),
        ),
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=4,
        no_log=False,
        api_key_override="fixture",
        verification_enabled=False,
        **options,
    )


@pytest.mark.parametrize("cleared_by", ["turn", "close"])
def test_a_copy_in_use_during_the_hide_is_cleared_when_the_turn_or_the_chat_ends(
    tmp_path, monkeypatch, cleared_by
):
    session = _session(tmp_path)
    prompts = [f"queued {SECRET}"]
    in_use = [True]

    def keeper(forms):
        if in_use:
            raise OSError("database is locked")
        prompts[:] = [hidden_words.mask_text(text, forms) for text in prompts]
        return True

    def refuse(_source, _target):
        raise PermissionError("in use")

    session.hidden_word_keepers = [keeper]
    session.store.append("user_message", {"content": f"my password is {SECRET}"})
    log = Path(session.store.path)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", refuse)
        assert hidden_words.hide(session, SECRET) is False
        assert _holds(log.read_text(encoding="utf-8"), SECRET)
        # Still in use when this turn ends: the words are not forgotten.
        assert hidden_words.forget_in_conversation(session) is False
    in_use.clear()
    if cleared_by == "turn":
        assert hidden_words.forget_in_conversation(session) is True
        assert not _holds(log.read_text(encoding="utf-8"), SECRET)
        assert not _holds(prompts[0], SECRET)
    session.close()
    assert not _holds(log.read_text(encoding="utf-8"), SECRET)
    assert not _holds(prompts[0], SECRET)


def test_a_code_that_is_a_number_in_json_text_leaves_it_valid_json():
    """A call's arguments are JSON text: a provider refuses a request that holds broken ones."""
    mask = hidden_words.MASK
    arguments = json.dumps(
        {"limit": 5000, "note": "PIN 5000", "rows": [5000, 7, 5000.5, 15000], "all": True}
    )
    nested = json.dumps({"body": arguments, "κλειδί": "5000"}, ensure_ascii=False)
    forms = hidden_words.spoken_forms("5000")
    (call, result) = hidden_words.masked(
        [{"function": {"arguments": arguments}}, {"role": "tool", "content": nested}], forms
    )
    masked_arguments = {
        "limit": mask,
        "note": f"PIN {mask}",
        "rows": [mask, 7, 5000.5, 15000],
        "all": True,
    }
    assert json.loads(call["function"]["arguments"]) == masked_arguments
    body = json.loads(result["content"])
    assert json.loads(body.pop("body")) == masked_arguments
    assert body == {"κλειδί": mask}


@pytest.mark.parametrize("value", ["true", "null", "n4821930", '4821"', "4111111111111111"])
def test_json_text_stays_valid_json_whatever_word_was_hidden(value):
    data = {
        "said": f"{value}, γεια\n4821930",
        "same": value,
        "flag": True,
        "none": None,
        "card": 4111111111111111,
    }
    text = json.dumps({"input": json.dumps(data)})
    message = {"role": "assistant", "content": text}
    out = hidden_words.masked(message, hidden_words.spoken_forms(value))["content"]
    read = json.loads(json.loads(out)["input"])
    assert read["same"] == hidden_words.MASK
    assert read["said"] == f"{hidden_words.MASK}, γεια\n4821930"
    assert (read["flag"], read["none"]) == (True, None)
    long_code = value == "4111111111111111"
    assert read["card"] == (hidden_words.MASK if long_code else 4111111111111111)


def test_a_code_a_call_was_given_as_a_number_leaves_the_log_and_the_counts_stay(tmp_path):
    store = _store(tmp_path)
    store.append("user_message", {"content": "my code is 482193"})
    call = {"name": "verify", "tool_call_id": "call_1", "arguments": {"code": 482193, "tries": 2}}
    store.append("tool_call", call)
    store.append("llm_usage", {"prompt_tokens": 482193, "output": 482193, "created_at": 482193})
    session = SimpleNamespace(store=store, messages=[])
    assert hidden_words.hide(session, "482193") is True
    store.close()
    _said, called, usage = [event["payload"] for event in read_session_events(store.path)]
    assert called == {**call, "arguments": {"code": hidden_words.MASK, "tries": 2}}
    # Numbers the engine counts and times by are no words of a call.
    assert usage == {"prompt_tokens": 482193, "output": 482193, "created_at": 482193}


@pytest.mark.parametrize("value", ["Tr<ee9!kalo", "a<1&b>", "ab```9147~~~cd"])
def test_the_words_leave_an_earlier_conversation_kept_as_reference(tmp_path, value):
    """An owl's earlier messages stand in a fence that spells some signs in another way."""
    kept = owl_source("Earlier conversation", f"Person: ο κωδικός μου είναι {value}, ναι")
    assert value not in kept
    store = _store(tmp_path)
    store.append("owl_history", {"content": kept})
    session = SimpleNamespace(store=store, messages=[{"role": "user", "content": kept}])
    page = f"<p>{html.escape(value)}</p>"
    store.append("tool_result", {"content": json.dumps({"html": page})})
    assert hidden_words.hide(session, value) is True
    hidden_words.forget_in_conversation(session)
    store.close()
    masked = owl_source(
        "Earlier conversation", f"Person: ο κωδικός μου είναι {hidden_words.MASK}, ναι"
    )
    history, result = [event["payload"]["content"] for event in read_session_events(store.path)]
    assert history == session.messages[0]["content"] == masked
    assert json.loads(result) == {"html": f"<p>{hidden_words.MASK}</p>"}
