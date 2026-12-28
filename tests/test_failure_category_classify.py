"""Regression tests for the shared failure-category classifier.

These lock the observability-spine contract: an arbitrary exception is mapped onto
exactly one real :class:`FailureCategory` (never the old ``"llm_error"`` literal), so
the diagnostic vocabulary joins across the chat/run path and subagents.
A readable-but-permanent provider status (auth / bad-request / model) is
reported as ``PROVIDER_ERROR`` and kept distinct from transient outages and from
genuine agent-implementation failures.
"""

from __future__ import annotations

import pytest

from alysis_code.failure_category import (
    FailureCategory,
    classify_failure_category,
    exit_code_for_failure,
    extract_status_code,
    is_context_window_exceeded_error,
)
from alysis_code.llm.types import LLMStreamInterruptedError, LLMStreamNoProgressError
from alysis_code.run_outcome import (
    AGENT_FAILURE_EXIT_CODE,
    INFRASTRUCTURE_FAILURE_EXIT_CODE,
    RunOutcome,
    extract_process_exit_code,
    run_outcome_for_exit_code,
)


class _StatusError(Exception):
    """Exception exposing an HTTP ``status_code`` like the provider client errors."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        # Throttling: explicit 429 or rate-limit language.
        (_StatusError("Too Many Requests", status_code=429), FailureCategory.PROVIDER_THROTTLED),
        (Exception("rate limit exceeded, slow down"), FailureCategory.PROVIDER_THROTTLED),
        # Infra: sandbox/docker backend unavailable.
        (
            Exception("Cannot connect to the Docker daemon at /var/run/docker.sock"),
            FailureCategory.INFRA_UNAVAILABLE,
        ),
        # Transient provider outage: retryable status or network language.
        (
            _StatusError("Service Unavailable", status_code=503),
            FailureCategory.PROVIDER_UNAVAILABLE,
        ),
        (
            _StatusError("Internal Server Error", status_code=500),
            FailureCategory.PROVIDER_UNAVAILABLE,
        ),
        (
            _StatusError("Provider extension error", status_code=599),
            FailureCategory.PROVIDER_UNAVAILABLE,
        ),
        (Exception("connection refused"), FailureCategory.PROVIDER_UNAVAILABLE),
        (Exception("read operation timed out"), FailureCategory.PROVIDER_UNAVAILABLE),
        # Permanent provider rejection: auth / bad request / unknown model.
        (_StatusError("Unauthorized", status_code=401), FailureCategory.PROVIDER_ERROR),
        (
            _StatusError("Param Incorrect: Not supported model MiMo-V2-Pro", status_code=400),
            FailureCategory.PROVIDER_ERROR,
        ),
        # The reproducible DeepSeek thinking-mode tool_choice 400 (status read from the message).
        (
            Exception(
                'LLM error 400: {"error":{"message":"Thinking mode does not support this tool_choice"}}'
            ),
            FailureCategory.PROVIDER_ERROR,
        ),
        # No provider signal at all -> a genuine agent-side failure.
        (ValueError("boom"), FailureCategory.IMPLEMENTATION_FAILED),
    ],
)
def test_classify_failure_category(error: Exception, expected: FailureCategory) -> None:
    assert classify_failure_category(error) is expected


def test_classify_missing_or_blank_signal_defaults_to_implementation_failed() -> None:
    # Absent or content-free failure signals must stay implementation-side.
    assert classify_failure_category(None) is FailureCategory.IMPLEMENTATION_FAILED
    assert classify_failure_category("") is FailureCategory.IMPLEMENTATION_FAILED
    assert classify_failure_category("   ") is FailureCategory.IMPLEMENTATION_FAILED


def test_classify_never_returns_legacy_literal() -> None:
    # The old hardcoded "llm_error" string is not a real category and must never appear.
    category = classify_failure_category(Exception("LLM error 400: bad request"))
    assert category.value != "llm_error"
    assert category.value in {member.value for member in FailureCategory}


def test_extract_status_code_from_message_and_attribute() -> None:
    assert extract_status_code(_StatusError("nope", status_code=404)) == 404
    assert extract_status_code(Exception("LLM error 404: not found")) == 404
    assert extract_status_code(ValueError("no status here")) is None


def test_extract_status_code_walks_exception_chain() -> None:
    inner = _StatusError("Unauthorized", status_code=401)
    try:
        try:
            raise inner
        except _StatusError as exc:
            raise RuntimeError("wrapped provider failure") from exc
    except RuntimeError as outer:
        assert extract_status_code(outer) == 401
        assert classify_failure_category(outer) is FailureCategory.PROVIDER_ERROR


@pytest.mark.parametrize(
    "message",
    [
        "LLM error 400: context_length_exceeded",
        "maximum context length is 128000 tokens",
        "prompt is too long: 200000 tokens > 180000 maximum",
        "input token count exceeds the model context window",
        # The same refusal as other services word it, with their own numbers inside.
        "LLM error 400: The input token count (1200000) exceeds the maximum number of tokens "
        "allowed (1048576).",
        "input length and `max_tokens` exceed context limit: 188240 + 21333 > 200000, "
        "decrease input length or `max_tokens` and try again",
        "This model's maximum prompt length is 131072 but the request contains 537812 tokens.",
        'LLM error 400: {"error":{"message":"too big","type":"exceed_context_size_error"}}',
        "request (40210 tokens) exceeds the available context size (32768 tokens), try increasing it",
        "Trying to keep the first 6170 tokens when context the overflows. However, the model is "
        "loaded with context length of only 4096 tokens, which is not enough.",
        "The number of tokens to keep from the initial prompt is greater than the context length.",
        "the input length exceeds the context length",
        "The decoder prompt (length 5000) is longer than the maximum model length of 4096.",
        "Prompt exceeds max length",
        "invalid params, context window exceeds limit (2013)",
        "Invalid request: Your request exceeded model token limit: 262144 (requested: 270000)",
        "InvalidParameter: Range of input length should be [1, 129024]",
        "prompt token count of 140000 exceeds the limit of 128000",
        "too many tokens: total number of tokens in the request (140000) exceeds the limit of "
        "128000",
        "the request exceeds the available context size, try increasing it",
        "LLM error 400: model_context_window_exceeded",
        "LLM error 400: context_size_limit_exceeded",
        "LLM error 400: context_token_limit_exceeded",
        "LLM error 400: max_context_tokens_exceeded",
        "LLM error 400: Please reduce the length of the messages or completion.",
        'LLM error 413: {"type":"error","error":{"type":"request_too_large","message":'
        '"Request exceeds the maximum size"}}',
        "LLM error 413: <html><title>413 Request Entity Too Large</title></html>",
        "LLM error 413: Request too large for this model on tokens per minute (TPM): Limit 6000, "
        "Requested 7012, please reduce your message size and try again.",
        pytest.param(
            "LLM error 400: prompt is too long. " + "παράθεση " * 900,
            id="quotes-a-long-text",
        ),
    ],
)
def test_context_window_classifier_recognizes_provider_variants(message: str) -> None:
    assert is_context_window_exceeded_error(Exception(message)) is True


@pytest.mark.parametrize(
    "message",
    [
        "LLM error 400: unsupported tool choice",
        "rate limit exceeded",
        "output token limit exceeded",
        "LLM error 400: max_tokens is too large: 32000. This model supports at most 16384 "
        "completion tokens, whereas you provided 32000.",
        "LLM error 400: The request's max_tokens (64000) exceeds the maximum of 8192 output tokens.",
        "LLM error 429: This request would exceed your organization's rate limit of 30,000 input "
        "tokens per minute.",
        "Request too large on tokens per min (TPM): Limit 30000, Requested 40000. The input or "
        "output tokens must be reduced.",
        "LLM error 400: Invalid 'input[3].call_id': string too long. Expected a string with "
        "maximum length 64, but got a string with length 80 instead.",
        "LLM error 400: Invalid 'tools[0].function.description': string too long. Expected a "
        "string with maximum length 1024.",
        "LLM error 400: image input exceeds the maximum size of 20MB",
        "LLM error 401: the request token is invalid",
        "LLM error 400: too many images in the request",
        "LLM error 500: context_deadline_exceeded",
        pytest.param(
            "LLM error 422: Input should be a valid list. "
            + "άσχετο " * 900
            + "prompt is too long",
            id="quotes-a-long-text",
        ),
    ],
)
def test_context_window_classifier_rejects_unrelated_failures(message: str) -> None:
    assert is_context_window_exceeded_error(Exception(message)) is False


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (Exception("LLM error 500: server unavailable"), INFRASTRUCTURE_FAILURE_EXIT_CODE),
        (
            Exception("LLM request failed: Name or service not known"),
            INFRASTRUCTURE_FAILURE_EXIT_CODE,
        ),
        (_StatusError("Unauthorized", status_code=401), AGENT_FAILURE_EXIT_CODE),
        (ValueError("agent bug"), AGENT_FAILURE_EXIT_CODE),
    ],
)
def test_exit_code_separates_infrastructure_from_real_failures(
    error: Exception,
    expected: int,
) -> None:
    assert exit_code_for_failure(error) == expected


def test_runner_outcome_recovers_harbor_nonzero_exit_code() -> None:
    error = RuntimeError("Command failed (exit 75): transient provider outage")

    assert extract_process_exit_code(error) == INFRASTRUCTURE_FAILURE_EXIT_CODE
    assert (
        extract_process_exit_code(RuntimeError("Agent failed with exit code 75"))
        == INFRASTRUCTURE_FAILURE_EXIT_CODE
    )
    assert run_outcome_for_exit_code(INFRASTRUCTURE_FAILURE_EXIT_CODE) is RunOutcome.INFRA_FAIL
    assert run_outcome_for_exit_code(AGENT_FAILURE_EXIT_CODE) is RunOutcome.FAIL


@pytest.mark.parametrize("error_type", [LLMStreamInterruptedError, LLMStreamNoProgressError])
def test_reply_that_never_finished_streaming_is_a_provider_outage(error_type) -> None:
    error = error_type("the stream ended before message_stop")
    assert classify_failure_category(error) is FailureCategory.PROVIDER_UNAVAILABLE
    assert exit_code_for_failure(error) == INFRASTRUCTURE_FAILURE_EXIT_CODE
