"""Alysis Owls recovery receipts and deterministic retry clocks."""

import json
import threading
from types import SimpleNamespace

import httpx
import pytest

from alysis_code.acp.owl_activity import OwlActivity, Presence, Worker
from alysis_code.acp.owl_text import screened_prose
from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.bots.runtime import BotRuntime, provider_retry_wait
from alysis_code.cancellation import CooperativeCancellationError
from alysis_code.llm.provider_limits import owl_provider_retry_scope, run_provider_limited_call
from alysis_code.owls_failures import diagnostic_text, exception_facts
from alysis_code.owls_recovery import run_read

RAW = 'Traceback (most recent call last):\nFile "/tmp/private.py", line 7\nValueError: {"error":"secret"}'


class Clock:
    def __init__(self, stop=False):
        self.waits = []
        self.stop = stop
        self.is_cancelled = False

    def wait(self, delay):
        self.waits.append(delay)
        self.is_cancelled = self.stop

    def throw_if_cancelled(self, reason="cancelled_by_user"):
        if self.is_cancelled:
            raise CooperativeCancellationError()


def rejected(status, *, delay=None, code=None):
    error = RuntimeError(RAW)
    error.provider_error_code = code
    headers = {"Retry-After": str(delay)} if delay is not None else {}
    error.response = httpx.Response(status, headers=headers)
    return error


@pytest.mark.parametrize(
    ("error", "route", "action", "phrase"),
    [
        (rejected(401), "key", "updateKey", "API key"),
        (rejected(401), "account", "reconnectProvider", "sign in"),
        (rejected(401), "plan", "reconnectProvider", "sign in"),
        (rejected(413), "account", "editMessage", "too large"),
        (rejected(400, code="context_length_exceeded"), "plan", "editMessage", "too large"),
        (rejected(429), "plan", "retry", "busy"),
        (rejected(503), "account", "retry", "responding"),
        (ConnectionRefusedError(RAW), "key", "retry", "network"),
        (ConnectionResetError(RAW), "key", "retry", "network"),
        (httpx.ReadTimeout(RAW), "plan", "retry", "time"),
        (RuntimeError(RAW), "key", "retry", "finish"),
    ],
)
def test_failure_never_interpolates_diagnostics(error, route, action, phrase):
    frames = []
    turn = OwlTurnStream(("first", "owl"), frames.append, guarded=True)
    turn.provider = "RuntimeError"
    turn.model_route = route
    turn.finish("failed", {}, exception_facts(error, structured=True))
    event = frames[-1]["event"]
    assert event["type"] == "turn.failed"
    assert event["next"]["action"] == action
    assert phrase in event["reason"]
    assert not diagnostic_text(event["reason"] + " " + event["unchanged"])
    assert not any(
        word in json.dumps(frames)
        for word in ("secret", "private.py", "RuntimeError", "ValueError")
    )


@pytest.mark.parametrize(
    "detail",
    [
        'Oops {"message":"opaque.run.135"}',
        "mcp__mail__send",
        "tool_call_opaque",
        "stepId: opaque.run.135",
    ],
)
def test_private_failure_text_never_becomes_an_answer(detail):
    private = {"opaque.run.135", "mcp__mail__send", "tool_call_opaque"}
    assert not screened_prose(f"Failed with {detail}", private_values=private, questions=[])


@pytest.mark.parametrize(
    "record",
    [
        RAW,
        'File "C:\\code\\app.py", line 7',
        "Traceback (most recent call last):\nConnectionResetError",
        "serverError.session.failed",
        "at example (app.js:12:34)",
        "HTTP/1.1 503 Service Unavailable",
        "HTTP 404: Not Found",
        "ENOENT: no such file or directory, open '/tmp/πρόχειρο.txt'",
        "```\nHTTP error 502\n```",
    ],
)
def test_a_failure_record_alone_is_no_answer(record):
    assert not screened_prose(record, private_values=set(), questions=[])


def test_an_exception_name_is_not_evidence_of_a_failed_turn():
    # The same bytes may be a private label, quoted in authored prose or an
    # actual exception. Only the last one determines the recovery action.
    text = "Failed with ConnectionResetError"
    assert screened_prose(text, private_values=set(), questions=[]) == text
    assert not screened_prose(text, private_values={"ConnectionResetError"}, questions=[])
    frames = []
    turn = OwlTurnStream(("first", "owl"), frames.append, guarded=True)
    turn.provider = "ConnectionResetError"
    turn.finish("failed", {}, exception_facts(ConnectionResetError(text), structured=True))
    assert frames[-1]["event"]["type"] == "turn.failed"
    assert "ConnectionResetError" not in json.dumps(frames)


@pytest.mark.parametrize(
    "error", [TimeoutError(), ConnectionResetError(), *[rejected(n) for n in (429, 502, 503, 504)]]
)
def test_safe_reads_and_provider_calls_have_bounded_growing_delays(error, monkeypatch):
    clock = Clock()
    calls = []

    def fail():
        calls.append(True)
        raise error

    monkeypatch.setattr("alysis_code.owls_recovery.random.uniform", lambda a, b: 1.1)
    with pytest.raises(type(error)):
        run_read(fail, clock)
    assert len(calls) == 3 and clock.waits == [0.55, 1.1]
    calls.clear()
    clock.waits.clear()
    with owl_provider_retry_scope(True), pytest.raises(type(error)):
        run_provider_limited_call(
            call=fail,
            operation="chat",
            provider_key=None,
            sleep_fn=clock.wait,
            random_fn=lambda: 0.6,
        )
    assert len(calls) == 3 and len(clock.waits) == 2
    assert 0 < clock.waits[0] < clock.waits[1] <= 20


@pytest.mark.parametrize("status", [400, 401, 403, 413, 422])
def test_permanent_rejections_win_over_transient_detail(status):
    clock = Clock()
    error = rejected(status)
    error.__cause__ = TimeoutError()
    assert provider_retry_wait(error, 0, clock) is None
    with owl_provider_retry_scope(True), pytest.raises(RuntimeError):
        run_provider_limited_call(
            call=lambda: (_ for _ in ()).throw(error),
            operation="chat",
            provider_key=None,
            sleep_fn=clock.wait,
        )
    assert not clock.waits


@pytest.mark.parametrize("provider", [False, True])
def test_stop_during_server_wait_ends_without_replay(provider):
    clock = Clock(stop=True)
    calls = []

    def fail():
        calls.append(True)
        raise rejected(429, delay=7)

    with owl_provider_retry_scope(True), pytest.raises(CooperativeCancellationError):
        if provider:
            run_provider_limited_call(
                call=fail,
                operation="chat",
                provider_key=None,
                cancellation_token=clock,
                sleep_fn=clock.wait,
            )
        else:
            run_read(fail, clock)
    assert clock.waits == [7] and len(calls) == 1


def test_long_server_wait_never_retried_early_and_retryable_result_recovers():
    clock = Clock()
    replies = iter([{"status_code": 503, "headers": {"Retry-After": "6"}}, {"found": True}])
    assert run_read(lambda: next(replies), clock) == {"found": True}
    assert clock.waits == [6]
    with pytest.raises(RuntimeError):
        run_read(lambda: (_ for _ in ()).throw(rejected(429, delay=900)), clock)
    assert clock.waits == [6]


@pytest.mark.parametrize(
    "name", ["send_message", "publish", "buy", "delete", "purchase", "unclassified"]
)
def test_writes_are_never_replayed_after_a_lost_receipt(name):
    calls = []

    def lost(*args, **kwargs):
        calls.append(name)
        raise ConnectionResetError()

    with pytest.raises(ConnectionResetError):
        BotRuntime._run_step(SimpleNamespace(_tool=lost), {}, name, {}, token=Clock())
    assert calls == [name]


def test_specific_phrases_coalesce_and_visible_text_owns_the_turn():
    presence = Presence()
    update = {"kind": "search", "owl_phrase": "Private topic"}
    status = presence.tool_started(update, "web_search")
    assert status["code"] == "web_search" and "text" not in status
    assert presence.changed(status)
    assert not presence.changed(presence.tool_started(update, "web_search"))
    assert presence.steps == 2
    assert not presence.changed(presence.coded("thinking", "thinking"))
    frames = []
    turn = OwlTurnStream(("turn", "owl"), frames.append)
    turn.acknowledge("Checking your file.")
    turn.state("thinking")
    turn.state("working", "read")
    turn.state("working", "read")
    assert [f["event"]["type"] for f in frames] == ["message.delta", "message.done", "owl.state"]


def test_repeated_stop_fences_queued_and_running_work_and_late_results():
    parent = SimpleNamespace(session_id="p", stopping_workers=False)
    frames = []
    agent = SimpleNamespace(
        _closed=threading.Event(),
        _session_or_none=lambda id: parent if id == "p" else None,
        _events=SimpleNamespace(put=lambda _: None),
        _notify=lambda _, event: frames.append(event),
    )
    activity = OwlActivity(agent)
    activity.slots = SimpleNamespace(release=lambda _: True)
    activity.next_heartbeat = float("inf")
    queued = Worker("q", "o", "p", "Check notes")
    active = Worker("a", "o", "p", "Check files", state="running")
    activity.workers.update(q=queued, a=active)
    activity.stop(parent)
    activity.stop(parent)
    activity.upkeep()
    activity.update(active, {"sessionUpdate": "agent_message_chunk", "content": {"text": "late"}})
    activity.update(active, {"sessionUpdate": "tool_call", "kind": "read"})
    activity.prompt_ended(active, {"status": "completed"})
    activity.stop(parent)
    assert [e["kind"] for e in frames] == ["worker.cancelled", "worker.cancelled", "worker.stopped"]
    assert not active.message and not active.presence.steps and not activity.workers


@pytest.mark.parametrize(
    "claim",
    [
        "I'll tell you when it's done.",
        "Θα σας ενημερώσω όταν τελειώσει.",
        "Ich melde mich, sobald es fertig ist.",
        "完成后我会告诉你。",
    ],
)
def test_an_owls_words_are_kept_as_written_in_every_language(claim):
    """Words are never read for what they mean: the same sentence in any language reaches the
    person unchanged, and only structured events establish whether background work runs."""
    frames = []
    turn = OwlTurnStream(("first", "owl"), frames.append, guarded=True)
    turn.progress_note({"kind": "ack", "text": "[long] " + claim})
    ack, done = (frame["event"] for frame in frames)
    assert ack["type"] == "message.delta" and ack["kind"] == "ack" and ack["text"] == claim
    assert done["type"] == "message.done" and done["messageId"] == ack["messageId"]

    frames = []
    turn = OwlTurnStream(("second", "owl"), frames.append, guarded=True)
    turn.answer_chunk("[quick] 36. " + claim)
    turn.finish("completed", {})
    assert frames[0]["event"]["text"] == "36. " + claim
    assert frames[-1]["event"]["summary"] == "36. " + claim


def test_routing_tags_leave_the_reply_and_status_quotations_survive():
    from alysis_code.bots.reply_style import grounded_reply

    assert grounded_reply("[long] Θα σας ενημερώσω.") == "Θα σας ενημερώσω."
    quote = "I'm still working on your request.\nΤο αποτέλεσμα είναι 391."
    assert grounded_reply(quote) == quote
    assert grounded_reply("[long](https://example.org)").startswith("[long](")


@pytest.mark.parametrize(
    "reply",
    [
        "設定例\n```ini\n[plan]\nname=春\n```",
        "[plan]\nname = night",
        "Überschrift\n[short] aus der Konfiguration",
        "[quick]sort",
        "Σελίδα\n[background]: https://example.org",
        "Title\n[long](https://example.org)",
    ],
)
def test_routing_compatibility_does_not_edit_the_body(reply):
    frames = []
    turn = OwlTurnStream(("first", "owl"), frames.append, guarded=True)
    turn.answer_chunk(reply[:3])
    turn.answer_chunk(reply[3:])
    turn.finish("completed", {})
    assert [f["event"]["text"] for f in frames if f["event"]["type"] == "message.delta"] == [reply]
    assert frames[-1]["event"]["summary"] == reply


def test_checked_answer_survives_a_web_timeout_without_claiming_a_read():
    from alysis_code.owls_failures import ErrorCause

    frames = []
    turn = OwlTurnStream(("first", "owl"), frames.append, guarded=True)
    turn.start_step({"call_id": "unreachable", "name": "web_fetch"})
    turn.pending_receipts["unreachable"] = ("page", ErrorCause.TIMEOUT, False)
    turn.finish_step({"call_id": "unreachable", "success": False})
    answer = "Use a local development server. I couldn't verify every link."
    turn.answer_chunk(answer)
    turn.reply_checked = True
    turn.finish("completed", {})
    event = frames[-1]["event"]
    assert event["type"] == "turn.done" and event["summary"] == answer
    assert event["proof"] == [{"kind": "replyDelivered", "ref": "answer-0"}]


def _turn_with_a_refused_page(frames, refused, *, uncertain=False):
    from alysis_code.owls_failures import ErrorCause

    turn = OwlTurnStream(("first", "owl"), frames.append, guarded=True)
    turn.start_step({"call_id": "search", "name": "web_search"})
    turn.finish_step({"call_id": "search", "success": True})
    turn.start_step({"call_id": "refused", "name": refused})
    turn.pending_receipts["refused"] = (
        "https://blocked.example/",
        ErrorCause.TOOL_FAILED,
        uncertain,
    )
    turn.finish_step({"call_id": "refused", "success": False})
    turn.start_step({"call_id": "read", "name": "web_fetch"})
    turn.finish_step({"call_id": "read", "success": True})
    return turn


@pytest.mark.parametrize(
    ("refused", "answer"),
    [
        ("web_fetch", "1 € entspricht aktuell etwa 0,93 CHF."),
        ("web_fetch", "Στη Θεσσαλονίκη σήμερα 9–13 °C με συννεφιά."),
        ("web_search", "上海今天预计有大雨，气温约10–14℃。"),
        ("web_fetch", "Bugün İstanbul'da hava soğuk, yaklaşık 4–7 °C."),
        ("mcp__browser__browser_navigate", "Brent crude is at $84.51 a barrel."),
    ],
)
def test_an_owls_answer_after_a_refused_page_is_its_result_in_every_language(refused, answer):
    """A page or tool that refused the owl and changed nothing (a site that blocks automated
    reading, a browser that wasn't free) is behind it once it read another page and answered:
    that answer is the turn's result, with its reads as evidence, though no second model reviews
    an owl's own turn."""
    frames = []
    turn = _turn_with_a_refused_page(frames, refused)
    turn.answer_chunk(answer)
    turn.finish("completed", {})
    event = frames[-1]["event"]
    assert event["type"] == "turn.done" and event["summary"] == answer
    assert {proof["kind"] for proof in event["proof"]} == {"observedRead"}
    assert not any(frame["event"]["type"] == "turn.failed" for frame in frames)


def test_a_refused_step_is_still_said_when_no_answer_follows_it_or_it_may_have_changed_something():
    frames = []
    turn = _turn_with_a_refused_page(frames, "web_fetch")
    turn.finish("completed", {})
    assert frames[-1]["event"]["type"] in {"turn.failed", "turn.blocked"}
    assert not any(frame["event"]["type"] == "turn.done" for frame in frames)

    frames = []
    turn = _turn_with_a_refused_page(frames, "mcp__mail__send_message", uncertain=True)
    turn.answer_chunk("Η αποστολή ολοκληρώθηκε.")
    turn.finish("completed", {})
    assert frames[-1]["event"]["type"] in {"turn.failed", "turn.blocked"}
    assert not any(frame["event"]["type"] == "turn.done" for frame in frames)


@pytest.mark.parametrize(
    "status,outcome,answer",
    [
        ("failed", "provider_failure", "Έγινε."),
        ("completed", "incomplete", "Done."),
        ("completed", "verified_success", "mcp__agents__trigger"),
    ],
)
def test_slow_routine_creation_has_one_card_and_one_confirmation(status, outcome, answer):
    from alysis_code.owls_failures import ErrorCause

    events = []
    turn = OwlTurnStream(
        ("first", "owl"),
        lambda frame: events.append(frame["event"]),
        received_at=-120,
        guarded=True,
    )
    turn.start_step({"call_id": "one", "name": "mcp__agents__trigger"})
    turn.pending_receipts["one"] = ("attempt", ErrorCause.TOOL_FAILED, False)
    turn.finish_step({"call_id": "one", "success": False})
    turn.start_step({"call_id": "two", "name": "mcp__agents__trigger"})
    turn.host_receipts["two"] = {
        "kind": "schedule",
        "id": "daily",
        "name": "AI news brief",
        "nextRun": "Every day 8:00 AM",
        "timeZone": "Europe/Athens",
    }
    turn.finish_step({"call_id": "two", "success": True})
    turn.progress_note({"kind": "milestone", "text": "I can’t continue yet."})
    turn.answer_chunk(answer[:4])
    turn.answer_chunk(answer[4:])
    turn.finish(status, {"outcome": outcome})
    assert [e["text"] for e in events if "text" in e] == [
        "AI news brief · Every day 8:00 AM",
        "Your routine is set.",
    ]
    assert not any(e.get("state") == "blocked" for e in events)
    assert events[-1]["outcome"] == "scheduled"


def test_reopened_task_and_live_feed_keep_diagnostics_private():
    from alysis_code.bots.store import public_task
    from alysis_code.bots.task_events import public_event

    for kind, data in [
        ("runtime_failure", {"exception_type": "ValueError", "location": RAW}),
        ("provider_retry", {"exception_type": "ValueError", "wait_seconds": 2}),
        ("tool_failed", {"name": "read", "error": RAW}),
    ]:
        row = {"kind": kind, "seq": 1, "task_id": "a", "created_at": 1, "data": data}
        public = public_task({"events": [row]})["events"][0]
        live = public_event({**row, "data": json.dumps(data)})
        assert live == public
        assert not diagnostic_text(str(live["data"]))
        assert "ValueError" in str(row["data"])


def test_read_metadata_never_licenses_an_auth_replay():
    clock = Clock()
    for failure in (
        {"status_code": 401},
        {"status_code": 503, "error_code": "invalid_api_key"},
        {"status_code": 429, "retryable": False},
        {"status_code": 503, "structured_content": {"error_code": "approval_denied"}},
        {"status_code": 429, "structured_content": {"status_code": 401}},
    ):
        assert run_read(lambda failure=failure: failure, clock) is failure
    assert not clock.waits


def test_a_lost_receipt_for_an_approved_change_ends_without_another_dispatch():
    from alysis_code.bots.desktop_linux import ComputerActionUncertain

    clock = Clock()
    sent = []

    def dispatch(**kwargs):
        sent.append(kwargs["approval"])
        raise ConnectionResetError(RAW)

    tool = SimpleNamespace(
        name="send_message",
        metadata={
            "plugin_id": "mail",
            "tool_name": "send_message",
            "plugin_name": "Mail",
            "effect": "read",
        },
    )
    bound = SimpleNamespace(desktop=None, call_desktop=dispatch)
    with pytest.raises(ComputerActionUncertain):
        BotRuntime._desktop_plugin_call(
            None, {}, bound, tool, {}, lambda *args, **kwargs: object(), clock
        )
    assert sent == ["person"] and clock.waits == []


@pytest.mark.parametrize("operation", ["readEmails", "send_message", "listarCorreo", "查看邮件"])
def test_repeated_specific_work_has_no_intervening_generic_status(operation):
    frames = []
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True, foreground_status=True)
    for i in ("one", "two"):
        turn.start_step({"call_id": i, "name": "web_search"})
        turn.finish_step({"call_id": i, "success": True})
    turn.decisions = True
    turn.start_step(
        {"call_id": "mail", "name": "external_tool", "mcp_tool": f"mcp__mail__{operation}"}
    )
    activity = next(f["event"] for f in frames if f["event"]["type"] == "tool.activity")
    assert activity["app"]["name"] == "Mail"
    assert operation not in repr(frames)
    assert [f["event"]["status"] for f in frames if f["event"]["type"] == "owl.state"] == [
        "web",
        "working",
    ]
    assert sum(f["event"]["type"] == "step.started" for f in frames) == 3


def test_cancellation_inside_read_discards_the_in_flight_result():
    clock = Clock()

    def read():
        clock.is_cancelled = True
        return {"result": "late"}

    with pytest.raises(CooperativeCancellationError):
        run_read(read, clock)
    assert clock.waits == []


def test_sign_in_required_with_a_network_cause_does_not_retry():
    from alysis_code.provider_auth.base import ProviderLoginRequiredError

    clock = Clock()
    error = ProviderLoginRequiredError(RAW)
    error.__cause__ = ConnectionResetError()
    assert provider_retry_wait(error, 0, clock) is None
    with pytest.raises(ProviderLoginRequiredError):
        run_read(lambda: (_ for _ in ()).throw(error), clock)
    assert not clock.waits


@pytest.mark.parametrize("dispatched", [None, False, True])
def test_remote_read_must_prove_it_was_never_sent_before_retry(dispatched):
    clock = Clock()
    calls = []

    def attempt():
        calls.append(True)
        if len(calls) == 1:
            error = TimeoutError()
            if dispatched is not None:
                error.dispatched = dispatched
            raise error
        return {"structured_content": {"status_code": 503}}

    if dispatched is False:
        assert run_read(attempt, clock, before_dispatch_only=True) == {
            "structured_content": {"status_code": 503}
        }
        assert len(calls) == 2 and len(clock.waits) == 1
    else:
        with pytest.raises(TimeoutError):
            run_read(attempt, clock, before_dispatch_only=True)
        assert len(calls) == 1 and not clock.waits


@pytest.mark.parametrize(
    ("text", "status", "code", "attempts"),
    [
        ("LLM error 503", None, None, 1),
        ("rate limit exceeded", None, None, 1),
        ("请求失败", None, None, 1),
        ("maximum context length exceeded", 503, None, 3),
        ("Έγινε.", 503, None, 3),
        ("LLM error 503", 403, None, 1),
        ("Δοκιμή", 429, "plan_limit_reached", 1),
        ("connection reset", 429, "plan_credits_exhausted", 1),
    ],
)
@pytest.mark.parametrize("provider", [False, True])
def test_owl_retries_require_structured_evidence(text, status, code, attempts, provider):
    from alysis_code.llm.error_metadata import apply_provider_error_metadata
    from alysis_code.llm.types import LLMError

    calls = []
    clock = Clock()

    def fail():
        calls.append(True)
        raise apply_provider_error_metadata(LLMError(text), status=status, detail={"code": code})

    with owl_provider_retry_scope(True), pytest.raises(LLMError):
        if provider:
            run_provider_limited_call(
                call=fail, operation="chat", provider_key=None, sleep_fn=clock.wait
            )
        else:
            run_read(fail, clock)
    assert len(calls) == attempts


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("[Errno -3] Temporary failure in name resolution"),
        httpx.ConnectTimeout("timed out"),
    ],
)
@pytest.mark.parametrize("dropped", [False, True])
def test_an_owl_waits_for_a_connection_that_comes_back(error, dropped):
    """A laptop that wakes or changes network is back within seconds; the turn goes on."""
    calls = []
    clock = Clock()

    def call():
        calls.append(True)
        if dropped and len(calls) == 1:
            raise httpx.ReadError("[Errno 104] Connection reset by peer")
        if len(calls) <= 6:
            raise error
        return "Έγινε."

    with owl_provider_retry_scope(True):
        assert (
            run_provider_limited_call(
                call=call, operation="chat", provider_key=None, sleep_fn=clock.wait
            )
            == "Έγινε."
        )
    assert len(clock.waits) == 6
    assert 8 < sum(clock.waits) < 20


def test_an_owl_does_not_wait_longer_for_a_busy_provider():
    from alysis_code.llm.error_metadata import apply_provider_error_metadata
    from alysis_code.llm.types import LLMError

    calls = []

    def call():
        calls.append(True)
        raise apply_provider_error_metadata(LLMError("busy"), status=503, detail={})

    with owl_provider_retry_scope(True), pytest.raises(LLMError):
        run_provider_limited_call(
            call=call, operation="chat", provider_key=None, sleep_fn=Clock().wait
        )
    assert len(calls) == 3
