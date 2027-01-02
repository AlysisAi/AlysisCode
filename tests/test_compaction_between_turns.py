"""A long chat is shortened after an answer, while nobody waits for the next one."""

from __future__ import annotations

import json
import queue
import threading
from contextlib import closing
from typing import Any

import httpx
import pytest

from alysis_code.agent import between_turns
from alysis_code.agent.between_turns import ShortenBetweenTurns
from alysis_code.compaction.conversation_compactor import MEMORY_MARKER
from alysis_code.ide import stdio_bridge
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.openai_compat import OpenAICompatClient
from tests.test_acp_agent import _owl_prompt
from tests.test_acp_owl_reload import load, setup
from tests.test_acp_resume_continuity import _offline as _offline
from tests.test_acp_session_load import _Engine
from tests.test_acp_session_load import workspace as workspace
from tests.test_ide_stdio_bridge import _wait_for_job_workers

WINDOW = 120_000
KEPT = "Η πτήση για Θεσσαλονίκη είναι στις 14 Μαΐου."
NOTES = {
    "greek": "Σημείωση {n}. " + "Το ξενοδοχείο έχει πρωινό και θέα. " * 90,
    "english": "Note {n}. " + "The hotel has breakfast and a view of the sea. " * 135,
}


class Provider:
    """A model that counts what it reads, and can be held while it writes a summary."""

    def __init__(self, api: str) -> None:
        self.api = api
        self.answered: list[str] = []
        self.summaries = 0
        self.refuse_summaries = False
        self.summary_begun = threading.Event()
        self.summary_may_end = threading.Event()
        self.summary_may_end.set()

    def client(self) -> Any:
        common: dict[str, Any] = {
            "base_url": "https://offline.invalid/v1",
            "api_key": "fixture",
            "model": "test-model",
            "transport": httpx.MockTransport(self),
        }
        if self.api == "messages":
            return AnthropicMessagesClient(**common)
        return OpenAICompatClient(**common)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/count_tokens"):
            return httpx.Response(404, json={})
        text = json.dumps(json.loads(request.content), ensure_ascii=False)
        if "work_done, open_threads, next_steps" in text:
            self.summaries += 1
            self.summary_begun.set()
            assert self.summary_may_end.wait(20)
            if self.refuse_summaries:
                return httpx.Response(400, json={"error": {"message": "No."}})
            summary = {"goal": "Ταξίδι", "constraints": [], "decisions": [KEPT]}
            summary |= {"work_done": [], "open_threads": [], "next_steps": []}
            return self.reply(json.dumps(summary, ensure_ascii=False), text)
        self.answered.append(text)
        return self.reply("Σημειώθηκε.", text)

    def reply(self, answer: str, read: str) -> httpx.Response:
        tokens = len(read.encode()) // 4
        if self.api == "messages":
            body = {"id": "m", "type": "message", "role": "assistant", "model": "test-model"}
            body |= {"content": [{"type": "text", "text": answer}], "stop_reason": "end_turn"}
            body |= {"usage": {"input_tokens": tokens, "output_tokens": 9}}
        else:
            message = {"role": "assistant", "content": answer}
            body = {"choices": [{"message": message, "finish_reason": "stop"}]}
            body |= {"usage": {"prompt_tokens": tokens, "completion_tokens": 9}}
        return httpx.Response(200, json=body)


class Chat:
    def __init__(
        self, host: _Engine, provider: Provider, runs: queue.Queue[Any], sid: str = ""
    ) -> None:
        self.host, self.provider, self.runs = host, provider, runs
        self.lines = 0
        self.sid = sid or host.call("session/new", setup(host))["sessionId"]
        if sid:
            load(host, sid, setup(host))

    @property
    def engine(self) -> Any:
        return self.host.agent._bridge._sessions[self.sid].agent_session

    @property
    def shortened(self) -> int:
        return self.engine.conversation_compactor.compactions_applied

    def say(self, text: str) -> None:
        self.lines += 1
        prompt = _owl_prompt(self.sid, f"turn-{id(self)}-{self.lines}", text)
        assert self.host.call("session/prompt", prompt)["stopReason"] == "end_turn"

    def left_alone(self) -> threading.Thread:
        """What the engine is doing with the chat after an answer."""
        return self.runs.get(timeout=10)

    def rest(self) -> None:
        run = self.left_alone()
        run.join(20)
        assert not run.is_alive()

    def fill(self, note: str) -> threading.Thread:
        """Talk until the engine, left alone, is at work on a summary."""
        for text in (KEPT, *[note.replace("{n}", "-") * 12] * 3):
            self.say(text)
            self.rest()
        for n in range(40):
            self.say(note.format(n=n))
            run = self.left_alone()
            while run.is_alive() and not self.provider.summary_begun.wait(0.01):
                pass
            if self.provider.summary_begun.is_set():
                return run
        raise AssertionError("The chat was never shortened.")

    def events(self, kind: str) -> list[dict[str, Any]]:
        return [e["payload"] for e in self.engine.store.events_snapshot() if e["type"] == kind]


@pytest.fixture
def runs(monkeypatch):
    """The thread at work on a chat, each time the engine is left alone with one."""
    seen: queue.Queue[Any] = queue.Queue()
    start = ShortenBetweenTurns.start

    def noted(self: ShortenBetweenTurns, session: Any) -> None:
        start(self, session)
        seen.put(self._run)

    monkeypatch.setattr(ShortenBetweenTurns, "start", noted)
    monkeypatch.setattr(between_turns, "QUIET_SECONDS", 0)
    return seen


@pytest.fixture
def compaction(monkeypatch):
    """The compaction settings of the chats a test opens, on a model with a small window."""
    settings: dict[str, Any] = {}
    config = stdio_bridge.load_config

    def small() -> Any:
        cfg = config()
        limits = {"context_window_tokens": WINDOW, "max_output_tokens": 1024}
        cfg.extra_fields["model_metadata_overrides"] = {"models": {"test-model": limits}}
        cfg.extra_fields["compaction"] = {**cfg.extra_fields.get("compaction", {}), **settings}
        return cfg

    monkeypatch.setattr(stdio_bridge, "load_config", small)
    return settings


CASES = pytest.mark.parametrize(("api", "note"), [("chat", "greek"), ("messages", "english")])


@CASES
def test_the_summary_comes_after_the_answer_and_the_next_line_finds_it(
    workspace, monkeypatch, runs, compaction, api, note
):
    provider = Provider(api)
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        chat = Chat(host, provider, runs)
        # The person has the answer while the model is still at work on the summary.
        provider.summary_may_end.clear()
        run = chat.fill(NOTES[note])
        long = provider.answered[-1]
        assert chat.shortened == 0
        provider.summary_may_end.set()
        run.join(20)
        assert provider.summaries == chat.shortened == 1

        # The next line is answered from the shortened chat, without a summary of its own.
        chat.say("Πότε πετάμε;")
        short = provider.answered[-1]
        assert provider.summaries == 1
        assert short.count(MEMORY_MARKER) == 1 and MEMORY_MARKER not in long
        assert len(short) < 0.8 * len(long) and "14 Μαΐου" in short
        # The host hears of it with that answer, as of a summary the turn made.
        reports = [u for u in host.updates(chat.sid) if u["sessionUpdate"] == "usage_update"]
        marks = [u.get("_meta", {}).get("alysis", {}).get("compacted") for u in reports]
        assert marks[-1] is True and not any(marks[:-1])
        chat.rest()
        _wait_for_job_workers(host.agent._bridge, timeout=5)
        summary = chat.engine.conversation_compactor.state.summary

    # It is in the saved chat too.
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        again = Chat(host, provider, runs, chat.sid)
        assert again.engine.conversation_compactor.state.summary == summary
        again.say("Και πότε γυρνάμε;")
        assert provider.summaries == 1
        assert provider.answered[-1].count(MEMORY_MARKER) == 1
        assert provider.answered[-1].count("Πότε πετάμε;") == 1
        again.rest()


@CASES
def test_a_line_during_the_summary_is_answered_at_once_and_nothing_is_lost(
    workspace, monkeypatch, runs, compaction, api, note
):
    provider = Provider(api)
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        chat = Chat(host, provider, runs)
        provider.summary_may_end.clear()
        run = chat.fill(NOTES[note])
        before = json.dumps(chat.engine.messages)
        try:
            chat.say("Πότε πετάμε;")
            # Answered, and the model still hasn't finished the summary.
            assert not run.is_alive() and not provider.summary_may_end.is_set()
        finally:
            provider.summary_may_end.set()
        whole = provider.answered[-1]
        assert MEMORY_MARKER not in whole and KEPT in whole
        said = NOTES[note].partition("{n}")[0]
        assert all(whole.count(f"{said}{n}. ") == 1 for n in range(chat.lines - 5))
        # Left alone again, the engine makes the summary, of the whole chat.
        chat.rest()
        assert chat.shortened == 1 == len(chat.events("conversation_summary_updated"))
        assert before[:-1] not in json.dumps(chat.engine.messages)
        chat.say("Και πότε γυρνάμε;")
        assert MEMORY_MARKER in provider.answered[-1]
        assert provider.answered[-1].count("Πότε πετάμε;") == 1
        chat.rest()


@CASES
def test_it_starts_halfway_between_the_level_after_a_cut_and_the_turns_own_start(
    workspace, monkeypatch, runs, compaction, api, note
):
    compaction["cache_aware_compaction"] = False  # One level for the whole chat.
    provider = Provider(api)
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        chat = Chat(host, provider, runs)
        chat.fill(NOTES[note]).join(20)
        checks = [c for c in chat.events("compaction_check") if "target_tokens" in c]
        start = max(c["effective_trigger_tokens"] for c in checks)
        halfway = min(c["effective_trigger_tokens"] for c in checks)
        target = checks[0]["target_tokens"]
        assert target < halfway < start
        assert halfway == pytest.approx((start + target) / 2, rel=0.01)
        # The last check is of the shortened chat, the one before it began the summary.
        *below, began, _after = [c for c in checks if c["effective_trigger_tokens"] == halfway]
        assert halfway < began["comparison_tokens"] <= start
        assert below and all(c["comparison_tokens"] <= halfway for c in below)
        assert provider.summaries == 1


def test_a_summary_the_model_refuses_leaves_the_chat_as_it_was(
    workspace, monkeypatch, runs, compaction
):
    provider = Provider("chat")
    provider.refuse_summaries = True
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        chat = Chat(host, provider, runs)
        chat.fill(NOTES["greek"]).join(20)
        assert chat.shortened == 0
        chat.say("Πότε πετάμε;")
        assert MEMORY_MARKER not in provider.answered[-1] and KEPT in provider.answered[-1]
        chat.rest()


def test_closing_a_chat_doesnt_wait_for_its_summary(workspace, monkeypatch, runs, compaction):
    provider = Provider("chat")
    try:
        with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
            chat = Chat(host, provider, runs)
            provider.summary_may_end.clear()
            run = chat.fill(NOTES["greek"])
            host.call("session/close", {"sessionId": chat.sid})
            assert not run.is_alive() and not provider.summary_may_end.is_set()
    finally:
        provider.summary_may_end.set()
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        again = Chat(host, provider, runs, chat.sid)
        again.say("Πότε πετάμε;")
        assert MEMORY_MARKER not in provider.answered[-1] and KEPT in provider.answered[-1]
        again.rest()


def test_ending_the_engine_stops_a_summary_at_once(workspace, monkeypatch, runs, compaction):
    provider = Provider("chat")
    try:
        with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
            chat = Chat(host, provider, runs)
            provider.summary_may_end.clear()
            run = chat.fill(NOTES["greek"])
        # The host ended the engine while the chat, answered, was being shortened: nothing is left
        # running to finish the summary after the engine has gone.
        assert not run.is_alive() and not provider.summary_may_end.is_set()
    finally:
        provider.summary_may_end.set()
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        again = Chat(host, provider, runs, chat.sid)
        again.say("Πότε πετάμε;")
        assert MEMORY_MARKER not in provider.answered[-1] and KEPT in provider.answered[-1]
        again.rest()


def test_a_line_right_after_the_answer_finds_the_chat_free(
    workspace, monkeypatch, runs, compaction
):
    monkeypatch.setattr(between_turns, "QUIET_SECONDS", 600)
    provider = Provider("chat")
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        chat = Chat(host, provider, runs)
        chat.say(KEPT)
        run = chat.left_alone()
        chat.say("Πότε πετάμε;")
        assert not run.is_alive()
        checks = [c for c in chat.events("compaction_check") if "target_tokens" in c]
        assert len(checks) == len(provider.answered) == 2
        chat.left_alone()


def test_nothing_runs_when_shortening_is_off(workspace, monkeypatch, runs, compaction):
    compaction["enabled"] = False
    provider = Provider("chat")
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        chat = Chat(host, provider, runs)
        for n in range(3):
            chat.say(NOTES["greek"].format(n=n) * 5)
            assert chat.left_alone() is None
        assert provider.summaries == 0


@pytest.mark.parametrize("kind", [{"subagent_depth": 1}, {"one_shot_execution": True}])
def test_only_a_chat_is_shortened(workspace, monkeypatch, runs, compaction, kind):
    provider = Provider("chat")
    with closing(_Engine(workspace, monkeypatch, provider.client())) as host:
        chat = Chat(host, provider, runs)
        for name, value in kind.items():
            monkeypatch.setattr(chat.engine, name, value)
        chat.say(KEPT)
        assert chat.left_alone() is None
