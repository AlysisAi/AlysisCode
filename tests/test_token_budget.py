from __future__ import annotations

import pytest

from alysis_code.model_registry import ModelMeta
from alysis_code.token_budget import (
    _TOKEN_ENCODING_NAME,
    _fallback_estimate_tokens,
    compute_input_budget,
    estimate_tokens,
    trim_text_to_budget,
)


def test_trim_text_to_budget_keeps_head_and_tail_with_marker() -> None:
    text = "HEAD " + ("middle " * 4000) + " TAIL"
    trimmed, was_trimmed = trim_text_to_budget(text, max_tokens=120)
    assert was_trimmed is True
    assert "HEAD" in trimmed
    assert "TAIL" in trimmed
    assert "[TRUNCATED FOR TOKEN BUDGET]" in trimmed


def test_output_capacity_does_not_consume_history_at_the_window_boundary():
    for maximum in (50_000, 524_288, 999_999, 1_000_000, 1_048_576):
        meta = ModelMeta("shared", 1_000_000, maximum)
        assert compute_input_budget(meta) == 949_488
        assert compute_input_budget(meta, requested_output_tokens=2048) == 997_440
        assert meta.max_output_tokens == maximum


def test_output_headroom_respects_smaller_plan_grants_and_separate_input_limits():
    meta = ModelMeta("shared", 1_000_000, 524_288, plan_output_ceiling=16_000)
    assert compute_input_budget(meta) == 983_488
    meta = ModelMeta("shared", 1_000_000, 524_288, max_input_tokens=200_000)
    assert compute_input_budget(meta) == 200_000
    assert compute_input_budget(meta, requested_output_tokens=1) == 200_000
    assert compute_input_budget(ModelMeta("small", 511, 480)) < 511


def test_compute_input_budget_with_clamp() -> None:
    cap = ModelMeta(
        model_name="tiny",
        context_window_tokens=2048,
        max_output_tokens=1800,
    )
    budget = compute_input_budget(cap, safety_margin=512)
    assert budget == 1433


def test_compute_input_budget_shared_window_keeps_input_room() -> None:
    # Kimi Code metadata declares max_output == context (a shared window, no
    # fixed output reservation). The budget must reserve a fraction, not the
    # whole window — regression for the fresh-session "context: 0% left" bug.
    cap = ModelMeta(
        model_name="k3",
        context_window_tokens=1_048_576,
        max_output_tokens=1_048_576,
    )
    budget = compute_input_budget(cap, safety_margin=512)
    assert budget == 995_635
    cap_small = ModelMeta(
        model_name="kimi-for-coding",
        context_window_tokens=262_144,
        max_output_tokens=262_144,
    )
    assert compute_input_budget(cap_small, safety_margin=512) == 248_524


def test_acp_can_estimate_while_the_vocabulary_loads(monkeypatch):
    from functools import lru_cache

    from alysis_code import token_budget

    pending = []

    class Encoder:
        def encode(self, text):
            return [1]

    @lru_cache(maxsize=1)
    def load():
        return Encoder()

    monkeypatch.setattr(token_budget, "_token_encoder", load)
    monkeypatch.setattr(token_budget, "_warming", token_budget.threading.Event())
    monkeypatch.setattr(
        token_budget.threading.Thread, "start", lambda thread: pending.append(thread)
    )
    token_budget.warm_token_encoder()
    token_budget.warm_token_encoder()
    assert len(pending) == 1
    assert estimate_tokens("hello world") == _fallback_estimate_tokens("hello world")
    assert not load.cache_info().currsize
    pending.pop().run()
    assert estimate_tokens("hello world") == 1


def test_estimate_tokens_returns_positive_for_non_empty() -> None:
    assert estimate_tokens("hello world") > 0


def test_large_counts_reuse_only_identical_text_for_the_same_encoder(monkeypatch):
    from collections import OrderedDict

    from alysis_code import token_budget

    class Encoder:
        calls = 0

        def encode(self, text):
            self.calls += 1
            return text

    encoder = Encoder()
    monkeypatch.setattr(token_budget, "_token_encoder", lambda: encoder)
    monkeypatch.setattr(token_budget, "_counts", OrderedDict())
    monkeypatch.setattr(token_budget, "_COUNT_CACHE_SIZE", 2)
    text = "Έλεγχος. " * 120
    assert estimate_tokens(text) == estimate_tokens(text) == len(text)
    assert encoder.calls == 1
    assert estimate_tokens(text + "!") == len(text) + 1
    assert estimate_tokens(text + "?") == len(text) + 1
    assert encoder.calls == 3
    assert len(token_budget._counts) == 2
    assert all(
        isinstance(digest, bytes) and len(digest) == 32 for _, digest in token_budget._counts
    )
    assert estimate_tokens(text) == len(text)
    assert encoder.calls == 4  # evicted
    encoder = Encoder()
    assert estimate_tokens(text) == len(text)
    assert encoder.calls == 1


def test_offline_estimates_do_not_replace_encoder_counts(monkeypatch):
    from alysis_code import token_budget

    class Encoder:
        ready = False

        def encode(self, text):
            if not self.ready:
                raise ValueError
            return [1]

    encoder = Encoder()
    monkeypatch.setattr(token_budget, "_token_encoder", lambda: encoder)
    monkeypatch.setattr(token_budget, "_warming", token_budget.threading.Event())
    text = "Ελληνικά και 日本語 " * 120
    assert estimate_tokens(text) == _fallback_estimate_tokens(text)
    encoder.ready = True
    assert estimate_tokens(text) == 1
    token_budget._warming.set()
    assert estimate_tokens(text) == _fallback_estimate_tokens(text)
    token_budget._warming.clear()
    assert estimate_tokens(text) == 1


def test_estimate_tokens_uses_tiktoken_encoder() -> None:
    import tiktoken

    text = "hello world\nκαλημέρα κόσμε"
    expected = len(tiktoken.get_encoding(_TOKEN_ENCODING_NAME).encode(text))

    assert estimate_tokens(text) == expected


def test_fallback_estimate_tokens_counts_token_like_pieces_not_characters() -> None:
    text = "hello, world!"

    assert _fallback_estimate_tokens(text) == 6
    assert _fallback_estimate_tokens(text) < len(text)


@pytest.mark.parametrize("words", ("hello world ", "καλημέρα κόσμε ", "保存的结果 "))
def test_text_that_names_a_control_token_is_counted_as_text(monkeypatch, words: str) -> None:
    import tiktoken

    from alysis_code import token_budget

    # One token for each byte, so the vocabulary does not have to be downloaded.
    encoder = tiktoken.Encoding(
        name="bytes",
        pat_str=r"(?s).",
        mergeable_ranks={bytes([value]): value for value in range(256)},
        special_tokens={"<|endoftext|>": 256},
    )
    monkeypatch.setattr(token_budget, "_token_encoder", lambda: encoder)
    monkeypatch.setattr(token_budget, "_warming", token_budget.threading.Event())
    text = words * 40 + "<|endoftext|>"
    assert estimate_tokens(text) == len(text.encode("utf-8"))


def test_a_vocabulary_download_that_never_ends_does_not_hold_up_the_chat(monkeypatch) -> None:
    from functools import lru_cache

    from alysis_code import token_budget

    answer = token_budget.threading.Event()
    loads = []

    class Encoder:
        def encode(self, text):
            return [1]

    @lru_cache(maxsize=1)
    def load():
        loads.append(token_budget.threading.current_thread())
        answer.wait(30)
        return Encoder()

    monkeypatch.setattr(token_budget, "_token_encoder", load)
    monkeypatch.setattr(token_budget, "_warming", token_budget.threading.Event())
    monkeypatch.setattr(token_budget, "_ENCODER_WAIT_SECONDS", 0.05, raising=False)
    text = "Πόσο χώρο έχει ακόμη η συνομιλία; "
    result = []
    asking = token_budget.threading.Thread(
        target=lambda: result.extend(estimate_tokens(text) for _ in range(3)), daemon=True
    )
    asking.start()
    asking.join(5)
    try:
        assert result == [_fallback_estimate_tokens(text)] * 3
    finally:
        answer.set()
    # One download is under way, and its vocabulary is used as soon as it is there.
    assert len(loads) == 1
    loads[0].join(5)
    assert estimate_tokens(text) == 1
