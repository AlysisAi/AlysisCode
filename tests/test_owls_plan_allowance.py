"""The hosted plan answers a used-up allowance and too many requests a minute with one code.

Only the wait it asks for tells them apart. A person whose week is used up must read that, and
when it resets, not "busy, try again in a minute". The gateway's own words never decide it.
"""

from __future__ import annotations

import time

import httpx
import pytest

from alysis_code.llm.openai_compat import OpenAICompatClient
from alysis_code.llm.provider_limits import (
    ProviderRetrySettings,
    owl_provider_retry_scope,
    run_provider_limited_call,
)
from alysis_code.llm.types import LLMError
from alysis_code.owls_failures import ErrorCause, exception_facts, failure_fields, model_cause

WORDS = [
    "Weekly fair-use limit reached (your plan's weekly usage allowance).",
    "Το εβδομαδιαίο όριο χρήσης εξαντλήθηκε.",
    "本周的使用额度已用完。",
]


def refusal(wait: int | None, message: str) -> LLMError:
    return OpenAICompatClient._error_from_response(
        httpx.Response(
            429,
            json={"error": {"code": "rate_limit_exceeded", "message": message}},
            headers={} if wait is None else {"Retry-After": str(wait)},
        )
    )


@pytest.mark.parametrize("message", WORDS)
@pytest.mark.parametrize("wait", [61, 40 * 60, 3 * 86_400, 604_800])
def test_a_used_up_allowance_names_the_plan_and_its_reset(wait, message):
    before = int(time.time())
    facts = exception_facts(refusal(wait, message), structured=True)
    assert model_cause(facts, "plan") == ErrorCause.PLAN_LIMIT
    assert before + wait <= facts["resetAt"] <= time.time() + wait + 1
    fields = failure_fields(ErrorCause.PLAN_LIMIT, reset_at=facts["resetAt"], structured=True)
    assert "body.resetsAt" in repr(fields)
    assert "minute" not in repr(fields)
    # Somebody else's service asking for a long wait says nothing about the person's plan.
    for route in ("key", "account"):
        assert model_cause(facts, route) == ErrorCause.PROVIDER_RATE_LIMITED


@pytest.mark.parametrize("message", WORDS)
@pytest.mark.parametrize("wait", [None, 5, 60])
def test_too_many_requests_a_minute_is_still_only_busy(wait, message):
    facts = exception_facts(refusal(wait, message), structured=True)
    assert model_cause(facts, "plan") == ErrorCause.PROVIDER_RATE_LIMITED


@pytest.mark.parametrize("message", WORDS)
def test_an_owl_does_not_ask_again_while_the_allowance_is_used_up(message):
    calls: list[int] = []

    def call(*_args, **_kwargs):
        calls.append(1)
        raise refusal(3 * 86_400, message)

    with owl_provider_retry_scope(True), pytest.raises(LLMError):
        run_provider_limited_call(
            call=call,
            provider_key="alysis",
            operation="chat",
            sleep_fn=lambda _seconds: None,
            retry_settings=ProviderRetrySettings(),
        )
    assert calls == [1]
