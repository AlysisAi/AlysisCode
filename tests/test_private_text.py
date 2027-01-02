"""What a person says about a password goes through. A password itself doesn't."""

import json
import os
import re
import time
from contextlib import closing
from pathlib import Path

import pytest

from alysis_code.acp.owl_text import screened_prose
from alysis_code.ide import protocol
from alysis_code.owls_artifacts import OutputError, create_output, read_output
from alysis_code.private_text import (
    holds_private_link,
    holds_private_text,
    private_spans,
    without_private_text,
)
from tests.test_acp_agent import _owl_events, _owl_prompt, _voice_session
from tests.test_acp_agent import host_for as _host_fixture
from tests.test_acp_session_load import _Engine, _Model, _said
from tests.test_acp_session_load import workspace as _workspace_fixture

host_for = _host_fixture
workspace = _workspace_fixture

EXAMPLES = json.loads(
    (Path(__file__).parent / "fixtures" / "private_text.json")
    .read_text(encoding="utf-8")
    .replace("§", "")
)
SENTENCES = [
    "My wifi password: currently it is too easy, so I want a new one",
    "Άλλαξε το password: είναι πολύ εύκολο",
    "我的 password：太简单了，请帮我换一个",
    "Open https://example.com/welcome?token=abc123def456ghi789 and tell me what it says",
]


def _found(text: str, **options: bool) -> list[str]:
    return [text[start:end] for start, end in private_spans(text, **options)]


@pytest.mark.parametrize("text", EXAMPLES["ordinary"])
def test_ordinary_words_and_links_hold_nothing_private(text):
    assert _found(text) == []
    assert without_private_text(text) == text


@pytest.mark.parametrize(("text", "private"), EXAMPLES["private"])
def test_a_key_or_a_password_is_found_and_only_that(text, private):
    assert _found(text) == private
    hidden = without_private_text(text)
    assert not any(value in hidden for value in private)


def test_what_stands_behind_a_hidden_value_is_read_again():
    assert "Kalokairi" not in without_private_text(
        'password = os.getenv("DB_PASSWORD", "Kalokairi2026!")'
    )
    assert "2027" not in without_private_text("password: Kalokairi2026 or Winter2027")


@pytest.mark.parametrize(("text", "private"), EXAMPLES["unfinished"])
def test_a_word_still_being_written_is_not_judged(text, private):
    assert _found(text, unfinished=True) == private


def test_a_command_over_several_lines_can_be_given_several_passwords():
    assert _found("tool --passwords \\\nhunter22 \\\nwinter33 \\\nsummer") == [
        "hunter22",
        "winter33",
    ]


def test_a_value_of_this_computers_own_keys_is_private_in_any_sentence(monkeypatch):
    monkeypatch.setattr(protocol, "_env_secret_values", lambda: ("blue cover",))
    assert _found("The logbook has a blue cover, and a blue cover it keeps") == ["blue cover"] * 2


@pytest.mark.parametrize(
    "piece",
    [
        "password: a ",
        "password:",
        "a",
        "a.",
        "x://",
        "password: <a ",
        "www.a?token=b ",
        "密码password：",
        " ",
        "- |",
        "-----BEGIN " + "PRIVATE KEY-----\n",
    ],
)
def test_a_long_text_takes_no_longer_than_its_length(piece):
    def seconds(size: int) -> float:
        text = piece * (size // len(piece))
        began = time.process_time()
        holds_private_text(text)
        return time.process_time() - began

    # Eight times the text. Far below the sixty-four times that looking back and forth would take.
    assert seconds(160_000) < 30 * max(seconds(20_000), 0.005)


def _asked(session_id: str, text: str) -> dict:
    """A message from the app, which can show a card."""
    params = _owl_prompt(session_id, "remind", text)
    params["_meta"]["alysis"]["owlTurn"]["decisionCards"] = 1
    return params


@pytest.mark.parametrize("text", SENTENCES)
def test_an_owl_gets_the_sentence_and_its_answer_is_shown(host_for, text):
    said = []

    def turn(session, message, token):
        said.append(message)
        for piece in re.split(r"(?<=\s)", text):  # A word at a time, as models send it.
            session.surface.emit_message_delta(piece)
        session.surface.emit_message_end(text)
        return 0

    host = host_for(turn)
    sid = _voice_session(host)
    host.call("session/prompt", _asked(sid, text))
    assert len(said) == 1 and text in str(said[0])
    events = _owl_events(host, sid)
    assert events[-1]["type"] == "turn.done"
    answer = "".join(event["text"] for event in events if event["type"] == "message.delta")
    assert answer.startswith(text.split(":")[0])


@pytest.mark.parametrize(
    "text",
    [
        "Use sk-" + "proj-abcdefghijklmnop1234567890 for it",
        "Το κλειδί: sk-" + "proj-abcdefghijklmnop1234567890",
        "我的 password：gh" + "p_abcdefghijklmnopqrstuvwxyz0123456789",
    ],
)
def test_an_owl_never_gets_a_key(host_for, text):
    said = []
    host = host_for(lambda session, message, token: said.append(message) or 0)
    sid = _voice_session(host)
    host.call("session/prompt", _asked(sid, text))
    events = _owl_events(host, sid)
    assert not said
    assert events[-1]["type"] == "turn.blocked"
    assert events[-1]["unblock"]["action"] == "modelAccess"
    assert not screened_prose(text, private_values=set(), questions=[])


def test_an_earlier_chat_comes_back_as_it_was_written_but_for_its_keys(workspace, monkeypatch):
    model = _Model("Εντάξει.")
    history = "\n".join(
        [
            *(f"User: {text}" for text in SENTENCES),
            "User: Ο κωδικός, password: Kalokairi2026!",
            "User: Use sk-" + "proj-abcdefghijklmnop1234567890",
        ]
    )
    with closing(_Engine(workspace, monkeypatch, model)) as engine:
        setup = engine.setup("")
        setup["_meta"]["alysis"].update(
            owlTurnEvents=True, owlProfile={"owlId": "juniper", "name": "Juin"}
        )
        sid = engine.call("session/new", setup)["sessionId"]
        params = _owl_prompt(sid, "next", "Et après ?")
        params["prompt"].insert(
            0,
            {
                "type": "text",
                "text": history,
                "annotations": {"audience": ["assistant"]},
                "_meta": {"alysis": {"owlHistory": True}},
            },
        )
        engine.call("session/prompt", params)
    sent = "\n".join(_said(model.requests[0], "user"))
    assert all(text in sent for text in SENTENCES)
    assert "Kalokairi2026!" in sent
    assert "abcdefghijklmnop1234567890" not in sent


@pytest.mark.parametrize("name", ["notes.txt", "notes.md", "notes.docx", "notes.pdf"])
def test_a_document_can_speak_of_a_password_and_hold_a_link(tmp_path, name):
    text = "\n\n".join(SENTENCES if name != "notes.pdf" else SENTENCES[::3])
    receipt = create_output(tmp_path, "owl", {"name": name, "summary": SENTENCES[0], "text": text})
    assert receipt["verified"] is True
    if not name.endswith(".pdf"):
        saved = read_output(tmp_path, "owl", path=receipt["path"])["text"]
        assert all(sentence in saved for sentence in SENTENCES)


@pytest.mark.parametrize("name", ["tasks.csv", "tasks.xlsx"])
def test_a_table_can_speak_of_a_password_and_hold_a_link(tmp_path, name):
    rows = [["Task"], *([text] for text in SENTENCES)]
    table = (
        {"rows": rows} if name.endswith(".csv") else {"sheets": [{"name": "Tasks", "rows": rows}]}
    )
    assert create_output(tmp_path, "owl", {"name": name, "summary": "Tasks", **table})["verified"]
    rows.append(["wifi password: Kalokairi2026!"])
    with pytest.raises(OutputError, match="private credentials"):
        create_output(tmp_path, "owl", {"name": f"more-{name}", "summary": "Tasks", **table})


@pytest.mark.parametrize("name", ["notes.md", "notes.txt", "notes.docx", "notes.pdf"])
@pytest.mark.parametrize(("text", "private"), EXAMPLES["private"][:12])
def test_a_document_never_holds_the_password_itself(tmp_path, name, text, private):
    with pytest.raises(OutputError, match="private credentials"):
        create_output(tmp_path, "owl", {"name": name, "summary": "Notes", "text": text})
    assert not any(files for _, _, files in os.walk(tmp_path))


@pytest.mark.parametrize(
    ("text", "private"),
    [
        ("Reset: https://example.com/reset?password_reset_token=q8Zx81kdPq0sWm22", True),
        ("看：example.com/a?token=abc123def456ghi789，谢谢", True),
        ("https://x.example/cb#id_token=abc123def456ghi789", True),
        ("https://store.example/a?sv=2026&sig=abcDEF%2B123456%3D", True),
        ("https://sso.example/in?ticket=ST-1856339-aA5Yuvrxzpv8Tau1cYQ7", True),
        ("https://x.example/a?access_token=<redacted>&u=1", True),
        ("https://help.example.com/?ticket=OPS-1234", False),
        ("https://example.com/forgot?reset_password=1", False),
        ("https://example.com/design/tokens?page=abc123def456ghi789", False),
        ("https://example.com/authors?author=maria-papadopoulou", False),
        ("Το token=abc123def456ghi789 δεν είναι σύνδεσμος", False),
        ("Schau auf https://example.com/ nach, token=abc123def456ghi789", False),
    ],
)
def test_a_link_that_lets_its_reader_in_is_told_from_every_other(text, private):
    assert holds_private_link(text) is private
