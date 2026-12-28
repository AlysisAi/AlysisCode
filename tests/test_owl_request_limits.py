"""Owls and tasks wait under their own account's limits of requests, and the person can see why."""

import json
import threading
import time as clock
from types import SimpleNamespace

import httpx
import pytest

from alysis_code.acp.owl_milestones import LIMIT_ANSWER_SECONDS, ModelWait
from alysis_code.agent.session import AgentSession
from alysis_code.ai_sources import AiSource, PlanModel, SourceModel, higher_plan_allows_more
from alysis_code.cancellation import CooperativeCancellationError, EventCancellationToken
from alysis_code.crash_diagnostics import build_error_event_fields
from alysis_code.llm.anthropic_messages import AnthropicMessagesClient
from alysis_code.llm.error_metadata import apply_provider_error_metadata
from alysis_code.llm.openai_compat import (
    OpenAICompatClient,
    alysis_request_limit,
    alysis_trial_error_message,
)
from alysis_code.llm.openai_responses import OpenAIResponsesClient
from alysis_code.llm.provider_limits import (
    ProviderRetrySettings,
    owl_provider_retry_scope,
    run_provider_limited_call,
)
from alysis_code.llm.types import LLMError
from alysis_code.owls_failures import exception_facts, failure_fields, model_cause

AT_ONCE = "Your account has reached its hosted request limit. Retry shortly."
PAUSE = "Too many requests. Retry in {} seconds. No generation was started or credits charged."


def a_minute(limit, seconds):
    return (
        f"Your account has reached the {limit} requests per minute limit. "
        f"Retry in {seconds} seconds. No generation was started or credits charged."
    )


def refused(message, *, wait=None, status=429, code="rate_limit_exceeded", client=None, limit=None):
    """The hosted gateway's answer as the client that asked reports it."""
    client = client or OpenAIResponsesClient._llm_error_from_response
    return client(
        httpx.Response(
            status,
            json={"error": {"message": message, "type": code, "code": code, "limit": limit}},
            headers={} if wait is None else {"Retry-After": str(wait)},
        )
    )


class Time:
    def __init__(self):
        self.now = 0.0
        self.waits = []

    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


def ask(answers, *, owl=True, cap=180.0, events=None, settings=None, **more):
    """One model request whose tries get ``answers`` in turn, the last one again and again."""
    time, tries = Time(), []

    def call():
        answer = answers[min(len(tries), len(answers) - 1)]
        tries.append(answer)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def run():
        with owl_provider_retry_scope(owl):
            return run_provider_limited_call(
                call=call,
                operation="chat",
                provider_key=None,
                sleep_fn=time.wait,
                clock_fn=lambda: time.now,
                random_fn=lambda: 0.5,
                retry_wall_clock_cap_seconds=cap,
                on_retry_event=None if events is None else events.append,
                **({"retry_settings": settings} if settings else {}),
                **more,
            )

    return run, time, tries


@pytest.mark.parametrize(
    ("message", "limit"),
    [
        (a_minute(20, 3), "minute"),
        (a_minute(30, 60), "minute"),
        (a_minute(1200, 1), "minute"),
        (AT_ONCE, "at_once"),
        (PAUSE.format(5), ""),
        ("Weekly fair-use limit reached (resets 2026-12-28).", None),
        ("Rate limit reached for requests per min (RPM): Limit 500.", None),
        ("Πάρα πολλά αιτήματα.", None),
    ],
)
@pytest.mark.parametrize(
    "client",
    [
        OpenAIResponsesClient._llm_error_from_response,
        OpenAICompatClient._error_from_response,
        AnthropicMessagesClient._llm_error_from_response,
    ],
)
def test_only_the_accounts_own_request_limits_are_known_as_such(message, limit, client):
    assert alysis_request_limit(refused(message, client=client)) == limit
    assert alysis_request_limit(refused(message, status=503, code="server_error")) is None
    assert alysis_request_limit(RuntimeError(message)) is None


@pytest.mark.parametrize("limit", [20, 30, 40])
def test_every_plans_limit_is_told_as_the_gateway_words_it(limit):
    assert alysis_trial_error_message(refused(a_minute(limit, 9))) == a_minute(limit, 9)


def test_an_owl_waits_for_its_turn_and_goes_on_by_itself():
    events = []
    run, time, tries = ask(
        [
            refused(a_minute(30, 42), wait=42),
            refused(PAUSE.format(3), wait=3),
            refused(AT_ONCE),
            refused(AT_ONCE),
            refused(a_minute(30, 20), wait=20),
            "Έτοιμο.",
        ],
        events=events,
    )
    assert run() == "Έτοιμο."
    assert time.waits == [43, 4, 6, 6, 21]
    assert [event.get("request_limit") for event in events] == [
        "minute",
        "minute",
        "at_once",
        "at_once",
        "minute",
    ]
    assert {event["reason"] for event in events} == {"provider_throttled"}


def test_waiting_for_a_turn_leaves_the_retries_of_a_real_failure():
    busy = apply_provider_error_metadata(LLMError("busy"), status=503, detail={})
    run, time, tries = ask([refused(AT_ONCE)] * 4 + [busy, busy, "done"])
    assert run() == "done"
    run, time, tries = ask([refused(AT_ONCE)] * 4 + [busy])
    with pytest.raises(LLMError, match="busy"):
        run()
    assert len(tries) == 4 + 3


def test_a_task_waits_for_the_persons_other_tasks_however_long_they_take():
    events = []
    answers = [refused(AT_ONCE, wait=5), refused(PAUSE.format(5), wait=5)] * 120
    slow = refused("Rate limit reached for requests.", wait=5)
    run, time, _ = ask([*answers, slow, "Gata."], owl=False, events=events)
    assert run() == "Gata."
    assert time.now > 20 * 60
    assert time.waits[0] == 6, "the wait the gateway names, a little spread"
    assert [event.get("request_limit") for event in events] == [*["at_once"] * 240, None]
    # What the provider itself refuses afterwards still has the usual time, and it ends.
    run, time, _ = ask([*answers, slow], owl=False)
    with pytest.raises(LLMError, match="Rate limit"):
        run()
    assert 100 < time.now - 240 * 6 <= 180


@pytest.mark.parametrize(
    "decision",
    [
        {"settings": ProviderRetrySettings(max_retries=1)},
        {"retry_deadline_allows": lambda wait: False},
    ],
)
def test_a_task_gives_up_on_its_own_limits_only_when_someone_said_so(decision):
    run, time, _ = ask([refused(AT_ONCE, wait=5)], owl=False, **decision)
    with pytest.raises(LLMError) as failed:
        run()
    assert time.now < 60
    # The app can say whose limit it was; the provider is not to blame.
    assert build_error_event_fields(failed.value)["model_failure"] == "own_requests_at_once"


def test_stop_ends_the_wait_for_other_tasks_at_once():
    stop, tries = threading.Event(), []
    token = EventCancellationToken(stop)

    def call():
        tries.append(1)
        threading.Timer(0.2, stop.set).start()
        raise refused(AT_ONCE, wait=30)

    started = clock.monotonic()
    with pytest.raises(CooperativeCancellationError):
        run_provider_limited_call(
            call=call, operation="chat", provider_key=None, cancellation_token=token
        )
    assert clock.monotonic() - started < 10
    assert len(tries) == 1


@pytest.mark.parametrize(
    ("limit", "known"),
    [("requests_at_once", "at_once"), ("requests_a_minute", "minute"), ("other", None), (3, None)],
)
def test_the_gateway_can_name_the_limit_whatever_the_wording(limit, known):
    error = refused("Vier Anfragen laufen schon.", limit=limit)
    assert alysis_request_limit(error) == known


@pytest.mark.parametrize("cap", [180.0, None])
@pytest.mark.parametrize("refusal", [refused(AT_ONCE), refused(a_minute(40, 60), wait=60)])
def test_a_limit_that_never_frees_up_still_ends(refusal, cap):
    run, time, _ = ask([refusal], cap=cap)
    with pytest.raises(LLMError):
        run()
    assert 115 < time.now <= 180


def test_a_provider_that_is_busy_is_not_the_accounts_limit():
    run, time, tries = ask([refused("Rate limit reached for requests.", wait=42)])
    with pytest.raises(LLMError):
        run()
    assert len(tries) == 1


BUSY = (
    "Hosted model capacity is busy. Retry in {} seconds. "
    "No generation was started or credits charged."
)


def busy(seconds, client=None):
    return refused(
        BUSY.format(seconds), wait=seconds, code="hosted_capacity_exceeded", client=client
    )


@pytest.mark.parametrize(
    "client",
    [
        OpenAIResponsesClient._llm_error_from_response,
        OpenAICompatClient._error_from_response,
        AnthropicMessagesClient._llm_error_from_response,
    ],
)
def test_an_owl_waits_while_alysis_servers_have_no_room(client):
    events = []
    answers = [refused(a_minute(30, 20), wait=20), *[busy(s, client) for s in (5, 5, 30, 5)]]
    run, time, _ = ask([*answers, "Fertig."], events=events)
    assert run() == "Fertig."
    assert time.waits == [21, 6, 6, 31, 6]
    # Only the first wait was the account's own limit, so only that one may offer a higher plan.
    assert [event.get("request_limit") for event in events] == ["minute", None, None, None, None]


def test_servers_that_stay_busy_still_end_the_turn():
    run, time, _ = ask([busy(5)], cap=None)
    with pytest.raises(LLMError) as failed:
        run()
    assert 115 < time.now <= 180
    assert "requestLimit" not in exception_facts(failed.value)


def test_servers_busy_for_long_are_reported_at_once():
    run, time, tries = ask([busy(600)])
    with pytest.raises(LLMError):
        run()
    assert len(tries) == 1 and not time.waits


def plan(plan_id, *, kind="plan"):
    model = PlanModel("model-a", "Model A", plan_id=plan_id)
    return AiSource("alysis", kind, "Alysis", (SourceModel("other", "Other"), model))


@pytest.mark.parametrize(
    ("source", "minute", "at_once"),
    [
        (plan(None), True, True),
        (plan("plan_5"), True, False),
        (plan("plan_15"), False, False),
        (plan("plan_5", kind="key"), False, False),
    ],
)
def test_a_higher_plan_is_offered_only_where_it_allows_more(source, minute, at_once):
    assert higher_plan_allows_more(source, "minute") is minute
    assert higher_plan_allows_more(source, "at_once") is at_once


def test_the_notice_names_the_limit_and_passes_with_the_wait():
    wait = ModelWait()
    payload = {"request_limit": "minute", "seconds": 41.5}
    wait.phase("request", "started", 0)
    assert wait.request_limit(payload, plan("plan_5"), 100) == {
        "per": "minute",
        "upgrade": True,
    }
    # The general "still waiting" notice never replaces it.
    assert wait.elapsed_update(120) is None and not wait.limit_passed(141)
    assert wait.limit_passed(141.5 + LIMIT_ANSWER_SECONDS)
    assert not wait.limit_passed(200)
    assert wait.elapsed_update(200) == 200


@pytest.mark.parametrize("source", [None, plan("plan_5", kind="account")])
def test_another_providers_pause_shows_no_plan_limit(source):
    payload = {"request_limit": "at_once", "seconds": 5}
    assert ModelWait().request_limit(payload, source, 0) is None
    assert ModelWait().request_limit({}, plan("plan_5"), 0) is None


@pytest.mark.parametrize(
    ("plan_id", "action", "key"),
    [("plan_5", "plans", "action.seePlans"), ("plan_15", "retry", "action.tryAgain")],
)
def test_a_turn_that_ends_at_the_limit_never_blames_the_provider(plan_id, action, key):
    error = RuntimeError("turn failed")
    error.__cause__ = refused(a_minute(30, 42), wait=42)
    facts = exception_facts(error, structured=True)
    assert json.loads(json.dumps(facts))["requestLimit"] == "minute"
    fields = failure_fields(
        model_cause(facts, "plan"),
        provider="Alysis",
        structured=True,
        request_limit=facts["requestLimit"],
        higher_plan=lambda per: higher_plan_allows_more(plan(plan_id), per),
    )
    assert fields["reason"] == "You've reached your Alysis plan limit."
    assert fields["copy"]["title"] == {"key": "title.planLimitWithoutReset"}
    assert fields["copy"]["body"] == {"key": "body.tryInAMinute"}
    assert fields["copy"]["action"] == {"key": key}
    assert fields["next"]["action"] == action


@pytest.mark.parametrize(
    ("limit", "logged"), [("at_once", "at_once"), ("minute", "minute"), ("?", None), (None, None)]
)
def test_the_app_learns_which_limit_a_task_waits_for(limit, logged):
    events, client = [], SimpleNamespace()
    session = SimpleNamespace(
        store=SimpleNamespace(append=lambda kind, payload: events.append((kind, payload))),
        surface=None,
    )
    AgentSession._bind_provider_retry_observer(session, client)
    client._provider_retry_event_observer({"reason": "provider_throttled", "request_limit": limit})
    ((kind, payload),) = events
    assert (kind, payload.get("request_limit")) == ("llm_call_retry", logged)


def test_a_turn_that_ends_on_the_pause_after_a_refusal_still_names_the_plans_limit():
    """The gateway's edge answers the requests after a refusal with a pause that names no limit.
    When the wait ends on such an answer, the owl's card is still about the plan's limit."""
    events = []
    run, time, _ = ask(
        [refused(a_minute(20, 50), wait=50), refused(PAUSE.format(9), wait=9)], events=events
    )
    with pytest.raises(LLMError) as ended:
        run()
    assert {event.get("request_limit") for event in events} == {"minute"}
    error = RuntimeError("turn failed")
    error.__cause__ = ended.value
    facts = exception_facts(error, structured=True)
    assert json.loads(json.dumps(facts))["requestLimit"] == "minute"
    fields = failure_fields(
        model_cause(facts, "plan"),
        provider="Alysis",
        structured=True,
        request_limit=facts["requestLimit"],
        higher_plan=lambda per: higher_plan_allows_more(plan("plan_5"), per),
    )
    assert fields["reason"] == "You've reached your Alysis plan limit."
    assert fields["copy"]["title"] == {"key": "title.planLimitWithoutReset"}

    # A pause that follows no refusal of the account's own names no limit of the plan's.
    run, time, _ = ask([refused(PAUSE.format(9), wait=9)])
    with pytest.raises(LLMError) as ended:
        run()
    assert "requestLimit" not in exception_facts(ended.value, structured=True)
