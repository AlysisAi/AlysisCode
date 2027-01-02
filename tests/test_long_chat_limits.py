"""A long chat on a model whose window is small, wrong in the catalog, or not known."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from alysis_code.agent_loop import AgentSession, create_session
from alysis_code.compaction.conversation_compactor import CompactionProfileName
from alysis_code.config import AppConfig
from alysis_code.llm.openai_compat import LLMError, LLMResponse, ToolCall
from alysis_code.message_redaction import HIDDEN_IN_COPY
from alysis_code.request_estimation import estimate_request_tokens
from alysis_code.session_store import read_session_events

_SUMMARY = json.dumps(
    {
        "goal": "Σχέδιο κήπου",
        "constraints": [],
        "decisions": [],
        "work_done": [],
        "open_threads": [],
        "next_steps": [],
    },
    ensure_ascii=False,
)


class _Model:
    """Answers any request within its real window and refuses the others."""

    def __init__(self, reply: str, window: int, *, model: str = "local-model") -> None:
        self.model = model
        self.temperature = 0.2
        self.reply = reply
        self.window = window
        self.accepted: list[int] = []
        self.refused: list[int] = []
        self.requests: list[list[dict[str, Any]]] = []

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> LLMResponse:
        size = estimate_request_tokens(messages, tools)
        if size > self.window:
            self.refused.append(size)
            raise LLMError(
                f"LLM error 400: request ({size} tokens) exceeds the available context size "
                f"({self.window} tokens)"
            )
        self.accepted.append(size)
        self.requests.append(messages)
        return LLMResponse(content=self.reply, tool_calls=[], raw={})


def _session(
    tmp_path: Path, *, window: int | None, profile: CompactionProfileName | None = None
) -> AgentSession:
    cfg = AppConfig(model="local-model", routing_mode="code_only", stream=False)
    if window is not None:
        cfg.extra_fields = {
            "model_metadata_overrides": {
                "models": {
                    "local-model": {"context_window_tokens": window, "max_output_tokens": 4096}
                }
            }
        }
    tmp_path.mkdir(exist_ok=True)
    session = create_session(
        cfg=cfg,
        root=tmp_path,
        mode="auto",
        yes=True,
        max_steps=20,
        no_log=False,
        api_key_override="x",
        session_log_dir_override=tmp_path / "sessions",
        **({"compaction_profile": profile} if profile else {}),
    )
    assert session.conversation_compactor is not None
    session.conversation_compactor._input_token_counter = None
    return session


def _connect(session: AgentSession, main: _Model, compactor: _Model) -> None:
    session.client = main  # type: ignore[assignment]
    assert session.conversation_compactor is not None
    session.conversation_compactor.compactor_client = compactor  # type: ignore[assignment]


def _fixed_tokens(session: AgentSession) -> int:
    """What every request of this session holds before anyone says anything."""
    return estimate_request_tokens(session.messages, session.tool_list)


def _chat(session: AgentSession, turns: int, words: str) -> None:
    for index in range(turns):
        session.messages.extend(
            [
                {"role": "user", "content": f"Μήνυμα {index}: {words}"},
                {"role": "assistant", "content": f"Απάντηση {index}: {words}"},
            ]
        )


def _written_files(session: AgentSession, count: int, words: str) -> None:
    for index in range(count):
        call = {
            "id": f"call_{index}",
            "type": "function",
            "function": {
                "name": "fs_write",
                "arguments": json.dumps(
                    {"path": f"{index}.txt", "content": words}, ensure_ascii=False
                ),
            },
        }
        session.messages.extend(
            [
                {"role": "user", "content": f"Γράψε το αρχείο {index}"},
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": call["id"], "content": '{"ok":true}'},
                {"role": "assistant", "content": "Έτοιμο."},
            ]
        )


@pytest.mark.parametrize("content", ["messages", "files written by a tool"])
def test_a_long_chat_continues_when_the_window_is_smaller_than_known(
    tmp_path: Path, content: str
) -> None:
    session = _session(tmp_path, window=None)
    try:
        window = _fixed_tokens(session) + 14_000
        main, compactor = _Model("Εντάξει.", window), _Model(_SUMMARY, window)
        _connect(session, main, compactor)
        if content == "messages":
            _chat(session, 12, "κήπος και λουλούδια " * 300)
        else:
            _written_files(session, 12, "κήπος και λουλούδια\n" * 600)
        assert session.run_turn("Τι έχουμε πει;") == 0
        assert main.refused
        assert "Τι έχουμε πει;" in json.dumps(main.requests[-1], ensure_ascii=False)
        # What was refused once is not sent again at that size.
        learned = bool(compactor.refused)
        compactor.refused.clear()
        _chat(session, 10, "κήπος και λουλούδια " * 300)
        assert session.run_turn("Και τώρα;") == 0
        assert not (learned and compactor.refused)
    finally:
        session.close()


def test_the_summary_request_fits_with_a_long_message_and_large_tool_calls(
    tmp_path: Path,
) -> None:
    session = _session(tmp_path, window=32_000)
    try:
        compactor = session.conversation_compactor
        assert compactor is not None
        model = _Model(_SUMMARY, 32_000)
        compactor.compactor_client = model  # type: ignore[assignment]
        _written_files(session, 6, "今天天气很好。\n" * 4000)
        session.messages.append({"role": "user", "content": "长文" * 9000})
        messages, changed = compactor.compact_for_overflow(
            messages=session.messages,
            tool_list=None,
            main_model="local-model",
            focus="长文" * 9000,
        )
        assert changed
        assert model.refused == []
        assert max(model.accepted) <= 32_000
        assert messages[-1]["content"] == "长文" * 9000
    finally:
        session.close()


def test_short_messages_reach_the_summary_whole_beside_a_huge_one(tmp_path: Path) -> None:
    session = _session(tmp_path, window=32_000)
    try:
        compactor = session.conversation_compactor
        assert compactor is not None
        rules = [f"Κανόνας {index}: μόνο βιολογικά προϊόντα, ποτέ {index}." for index in range(20)]
        chunk = [{"role": "user", "content": rule} for rule in rules]
        chunk.append({"role": "tool", "tool_call_id": "a", "content": "log line\n" * 60_000})
        prepared = compactor._prepare_chunk_messages_for_compactor(chunk, 4000)
        assert [message["content"] for message in prepared[:20]] == rules
        assert estimate_request_tokens(prepared, None) <= 4000
        assert len(prepared[20]["content"]) > 4000
    finally:
        session.close()


def test_a_shortened_request_is_sent_even_when_the_estimate_is_over_the_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _session(tmp_path, window=None)
    try:
        window = _fixed_tokens(session) + 14_000
        main = _Model("Εντάξει.", window)
        _connect(session, main, _Model(_SUMMARY, window))
        compactor = session.conversation_compactor
        assert compactor is not None
        monkeypatch.setattr(compactor, "request_fits_input_budget", lambda **_kwargs: False)
        _chat(session, 12, "κήπος και λουλούδια " * 200)
        assert session.run_turn("Συνέχισε") == 0
        assert len(main.refused) >= 1 and len(main.accepted) == 1
        warnings = [
            event["payload"]
            for event in read_session_events(session.store.path)
            if event["type"] == "compaction_warning"
        ]
        assert any(w["warning"] == "context_overflow_retry_still_oversized" for w in warnings)
    finally:
        session.close()


def test_a_request_that_can_never_fit_ends_with_the_refusal(tmp_path: Path) -> None:
    session = _session(tmp_path, window=None)
    try:
        main = _Model("Εντάξει.", 500)
        _connect(session, main, _Model(_SUMMARY, 32_000))
        _chat(session, 4, "κήπος " * 400)
        with pytest.raises(LLMError, match="available context size"):
            session.run_turn("Συνέχισε")
        assert len(main.refused) <= 10
    finally:
        session.close()


@pytest.mark.parametrize("reply", ["Μιλήσαμε για τον κήπο.", "", '{"error": "无法总结"}'])
@pytest.mark.parametrize("profile", ["chat", "execution"])
def test_a_model_that_cannot_write_the_summary_does_not_end_the_chat(
    tmp_path: Path, reply: str, profile: str
) -> None:
    session = _session(tmp_path, window=None, profile=profile)
    try:
        window = _fixed_tokens(session) + 14_000
        main = _Model("Εντάξει.", window)
        _connect(session, main, _Model(reply, window))
        _chat(session, 12, "κήπος και λουλούδια " * 300)
        for request in ("Τι έχουμε πει;", "Και μετά;"):
            assert session.run_turn(request) == 0
            sent = json.dumps(main.requests[-1], ensure_ascii=False)
            assert request in sent
        # What had to go can still be found, and what the model did write is kept.
        assert "history/chunk_0001.jsonl" in sent
        assert reply.startswith("{") or reply in sent
        archived = next((tmp_path / "sessions").rglob("chunk_0001.jsonl"))
        assert "Απάντηση 0" in archived.read_text(encoding="utf-8")
    finally:
        session.close()


@pytest.mark.parametrize("key", ["ghp_" + "R4nd0mLettersForThisTest0nly1234567", ""])
@pytest.mark.parametrize("where", ["earlier messages", "the request"])
def test_a_model_sent_to_the_moved_out_messages_learns_that_keys_are_hidden_there(
    tmp_path: Path, where: str, key: str
) -> None:
    session = _session(tmp_path, window=None)
    try:
        window = _fixed_tokens(session) + 14_000
        main = _Model("Εντάξει.", window)
        _connect(session, main, _Model("", window))
        words = "κήπος και λουλούδια " * 300
        request = "Τι έχουμε πει;"
        if where == "earlier messages":
            _chat(session, 12, f"{key} {words}")
        else:
            request = f"Διάβασε το: {words * 8}{key} {words * 8}. Τι λέει;"
        assert session.run_turn(request) == 0
        sent = json.dumps(main.requests[-1], ensure_ascii=False)
        assert "history/chunk_0001.jsonl" in sent
        assert (HIDDEN_IN_COPY in sent) is bool(key)
        archived = next((tmp_path / "sessions").rglob("chunk_0001.jsonl"))
        stored = archived.read_text(encoding="utf-8")
        assert "λουλούδια" in stored and ("<redacted>" in stored) is bool(key)
        assert not key or key not in stored
    finally:
        session.close()


class _Unavailable(_Model):
    """A summary model that cannot answer until it is back."""

    def __init__(self, error: str) -> None:
        super().__init__(_SUMMARY, 200_000)
        self.error: str | None = error
        self.calls = 0

    def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        if self.error is not None:
            raise LLMError(self.error)
        return super().chat(**kwargs)


def test_a_service_that_is_down_during_the_shortening_is_named_and_nothing_is_lost(
    tmp_path: Path,
) -> None:
    session = _session(tmp_path, window=None)
    try:
        window = _fixed_tokens(session) + 14_000
        main, down = _Model("Εντάξει.", window), _Unavailable("LLM error 503: service unavailable")
        _connect(session, main, down)
        _chat(session, 5, "κήπος και λουλούδια " * 300)
        said = session.messages[-10:]
        with pytest.raises(LLMError, match="503"):
            session.run_turn("Τι έχουμε πει;")
        # Asked once, not again with less and less text as if it had been too long.
        assert down.calls == 1 and len(main.refused) == 1
        assert all(message in session.messages for message in said)
        _connect(session, main, _Model(_SUMMARY, window))
        assert session.run_turn("Και τώρα;") == 0
    finally:
        session.close()


def test_switching_to_a_smaller_model_shortens_the_chat_to_that_model(tmp_path: Path) -> None:
    from alysis_code.config import clone_cfg
    from alysis_code.ide.stdio_bridge import _refresh_agent_session_config

    session = _session(tmp_path, window=400_000)
    try:
        cfg = clone_cfg(session.cfg)
        cfg.model = "other-model"
        cfg.extra_fields["model_metadata_overrides"] = {
            "models": {"other-model": {"context_window_tokens": 48_000, "max_output_tokens": 4096}}
        }
        _refresh_agent_session_config(session, cfg)
        compactor = session.conversation_compactor
        assert compactor is not None
        compactor._input_token_counter = None
        main, summaries = (_Model(r, 48_000, model="other-model") for r in ("Fertig.", _SUMMARY))
        _connect(session, main, summaries)
        _chat(session, 20, "Garten und Blumen, größer und schöner " * 200)
        assert session.run_turn("Was haben wir besprochen?") == 0
        # Shortened before the request, not after the new model had refused it.
        assert main.refused == summaries.refused == []
        assert len(main.accepted) == 1
    finally:
        session.close()


def test_a_failed_model_switch_leaves_the_chat_on_its_old_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alysis_code.config import clone_cfg
    from alysis_code.ide.stdio_bridge import _ensure_chat_loop_facade

    loop = _ensure_chat_loop_facade()

    session = _session(tmp_path, window=400_000)
    try:
        before = session.conversation_compactor
        assert before is not None
        registry = before._model_registry
        cfg = clone_cfg(session.cfg)
        cfg.model = "other-model"

        def fail(*_args: Any, **_kwargs: Any) -> None:
            raise RuntimeError("refused")

        monkeypatch.setattr(loop, "_refresh_chat_hud_context_cache", fail)
        with pytest.raises(RuntimeError):
            loop._apply_config_menu_changes_to_session(session=session, cfg=cfg)
        assert session.conversation_compactor is before
        assert before._model_registry is registry
    finally:
        session.close()


def test_the_request_being_worked_on_is_never_reduced_to_nothing(tmp_path: Path) -> None:
    probe = _session(tmp_path / "probe", window=32_000)
    fixed = estimate_request_tokens(probe.messages, None)
    probe.close()
    # The instructions alone are over the level where a chat is shortened, so
    # every step looks for something more to remove.
    window = int(fixed * 1.12)
    session = _session(tmp_path / "chat", window=window)
    request = "Διάβασε τη λίστα και πες μου την τελευταία γραμμή"
    try:
        compactor = session.conversation_compactor
        assert compactor is not None
        compactor.compactor_client = _Model(_SUMMARY, 32_000)  # type: ignore[assignment]
        _chat(session, 3, "κήπος και λουλούδια " * 40)
        messages, changed = compactor.compact_for_overflow(
            messages=[*session.messages, {"role": "user", "content": request}],
            tool_list=None,
            main_model="local-model",
        )
        assert changed
        assert request in json.dumps(messages, ensure_ascii=False)
    finally:
        session.close()


class _PageReader:
    """Reads a saved result page by page, from what it can still see, until its last line."""

    temperature = 0.2

    def __init__(self, locator: str, window: int, asked_bytes: int | None) -> None:
        self.model = "local-model"
        self.locator = locator
        self.window = window
        self.asked_bytes = asked_bytes
        self.pages = 0

    def chat(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        **_kwargs: Any,
    ) -> LLMResponse:
        size = estimate_request_tokens(messages, tools)
        if size > self.window:
            raise LLMError(
                f"LLM error 400: request ({size} tokens) exceeds the available context size "
                f"({self.window} tokens)"
            )
        offset = 0
        for message in messages:
            if message["role"] != "tool":
                continue
            page = json.loads(message["content"])
            if "last line" in str(page.get("content")):
                return LLMResponse(content="Found the last line.", tool_calls=[], raw={})
            offset = max(offset, page.get("next_offset") or 0)
        self.pages += 1
        arguments: dict[str, Any] = {"locator": self.locator, "offset": offset}
        if self.asked_bytes is not None:
            arguments["max_bytes"] = self.asked_bytes
        return LLMResponse(
            content="",
            tool_calls=[
                ToolCall(
                    id=f"page-{self.pages}",
                    name="session_artifact_read",
                    arguments=arguments,
                )
            ],
            raw={},
        )


@pytest.mark.parametrize("asked_bytes", (None, 1_000_000))
@pytest.mark.parametrize(
    "line",
    ("A record from the saved result.\n", "Μια γραμμή του αποτελέσματος.\n", "保存的结果。\n"),
)
def test_a_saved_result_can_be_read_to_its_end_on_a_small_window(
    tmp_path: Path, line: str, asked_bytes: int | None
) -> None:
    window = 40_000
    session = _session(tmp_path, window=window)
    path = session.store.session_artifact_layout.artifact_fs_path("tool_outputs", "saved.txt")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = line * (140_000 // len(line.encode("utf-8"))) + "last line\n"
    path.write_text(text, encoding="utf-8")
    model = _PageReader(
        session.store.session_artifact_layout.locator_for_path(path), window, asked_bytes
    )
    _connect(session, model, _Model(_SUMMARY, 200_000))
    try:
        assert session.run_turn("Read the saved result to its end.") == 0
    finally:
        session.close()
    assert session.messages[-1]["content"] == "Found the last line."


@pytest.mark.parametrize(
    ("error", "attempt_calls", "words"),
    (
        ("LLM error 503: overloaded", 1, "water the plants "),
        ("LLM error 429: rate limit exceeded", 1, "πότισε τα φυτά "),
        ("LLM error 400: the content was declined", 2, "给植物浇水"),
    ),
)
def test_a_failed_summary_is_not_requested_again_at_every_step(
    tmp_path: Path, error: str, attempt_calls: int, words: str
) -> None:
    session = _session(tmp_path, window=60_000)
    compactor = _Unavailable(error)
    _connect(session, _Model("ok", 60_000), compactor)
    assert session.conversation_compactor is not None

    def step() -> tuple[int, bool]:
        """One more exchange, then what happens before the next request."""
        before = compactor.calls
        _chat(session, 1, words * 20)
        session.messages, changed = session.conversation_compactor.maybe_compact(
            messages=session.messages, tool_list=session.tool_list, main_model="local-model"
        )
        return compactor.calls - before, changed

    try:
        while (calls := step()[0]) == 0:
            pass
        assert calls == attempt_calls
        assert [step() for _ in range(3)] == [(0, False)] * 3
        # It is made once there is less room, when the model is back.
        compactor.error = None
        while not step()[1]:
            assert estimate_request_tokens(session.messages, session.tool_list) < 60_000
    finally:
        session.close()
