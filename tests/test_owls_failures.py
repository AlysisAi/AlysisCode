import errno
import json
import os
import re
import socket
import time
from pathlib import Path
from types import SimpleNamespace

import httpcore
import httpx
import pytest

from alysis_code.acp.owl_turn import OwlTurnStream
from alysis_code.agent.connector_result_evidence import ConnectorLinkEvidence
from alysis_code.agent.reply_check import ReplyCheck
from alysis_code.agent.turn.events import _emit_tool_call_started_event
from alysis_code.ide.event_stream import EventContext, ProtocolEventSurface
from alysis_code.llm.error_metadata import apply_provider_error_metadata
from alysis_code.llm.provider_limits import owl_provider_retry_scope, run_provider_limited_call
from alysis_code.llm.types import (
    LLMError,
    LLMMalformedReplyError,
    LLMStreamInterruptedError,
    LLMStreamTruncatedError,
)
from alysis_code.owls_failures import (
    COPY,
    ErrorCause,
    diagnostic_record,
    display_name,
    exception_facts,
    failure_fields,
    model_cause,
    tool_cause,
    user_approval_ended,
)
from alysis_code.provider_auth.base import ProviderLoginRequiredError


@pytest.mark.parametrize(
    ("route", "status", "code", "expected"),
    [
        ("key", 401, "invalid_api_key", ErrorCause.KEY_INVALID),
        ("account", 401, "authentication_error", ErrorCause.PROVIDER_SIGNED_OUT),
        ("key", 429, "insufficient_quota", ErrorCause.KEY_QUOTA),
        ("key", 429, "usage_limit_reached", ErrorCause.KEY_QUOTA),
        ("account", 429, "rate_limit_exceeded", ErrorCause.PROVIDER_RATE_LIMITED),
        ("plan", 502, "", ErrorCause.PROVIDER_OUTAGE),
        ("plan", 503, "", ErrorCause.PROVIDER_OUTAGE),
        ("plan", 504, "", ErrorCause.TIMEOUT),
        ("plan", 403, "plan_inactive", ErrorCause.PLAN_INACTIVE),
        ("plan", 429, "plan_limit_reached", ErrorCause.PLAN_LIMIT),
        ("account", 403, "content_policy_violation", ErrorCause.SAFETY),
        # A model outside the plan, an account the service refuses, a model that is gone.
        ("plan", 403, "model_not_allowed", ErrorCause.PROVIDER_NOT_CONNECTED),
        ("plan", 403, "free_mailbox_conflict", ErrorCause.PROVIDER_NOT_CONNECTED),
        ("plan", 403, "service_region_unavailable", ErrorCause.PROVIDER_NOT_CONNECTED),
        ("key", 403, "permission_denied", ErrorCause.PROVIDER_NOT_CONNECTED),
        ("key", 404, "model_not_found", ErrorCause.PROVIDER_NOT_CONNECTED),
    ],
)
def test_model_failures_keep_route_and_leave_provider_diagnostics_private(
    route, status, code, expected
):
    detail = {
        "code": code,
        "message": "Weekly fair-use limit reached ("
        if expected == ErrorCause.PLAN_LIMIT
        else "private diagnostic",
    }
    error = apply_provider_error_metadata(
        LLMError(f"LLM error {status}: {json.dumps({'error': detail})}"),
        status=status,
        detail=detail,
    )
    for structured in (False, True):
        facts = exception_facts(error, structured=structured)
        assert model_cause(facts, route) == expected
    fields = failure_fields(expected, provider="Test provider")
    assert "private diagnostic" not in repr(fields)


@pytest.mark.parametrize(
    "status,code,cause",
    [
        (403, "plan_inactive", ErrorCause.PLAN_INACTIVE),
        (429, "plan_limit_reached", ErrorCause.PLAN_LIMIT),
        (402, "plan_credits_exhausted", ErrorCause.PLAN_LIMIT),
        (429, "rate_limit_exceeded", ErrorCause.PROVIDER_RATE_LIMITED),
        (400, "bad_input", ErrorCause.UNKNOWN),
    ],
)
def test_owl_recovery_uses_the_declared_error_across_translations(status, code, cause):
    from alysis_code.llm.openai_compat import OpenAICompatClient

    results = []
    for message in (
        "Weekly fair-use limit reached (test)",
        "Insufficient credits.",
        "Context overflow. Request too large.",
        "Se alcanzó el límite.",
        "Το αίτημα είναι μεγάλο.",
        "请求过大。",
    ):
        error = OpenAICompatClient._error_from_response(
            httpx.Response(
                status,
                json={"error": {"code": code, "message": message}},
                headers={"Retry-After": "30"},
            )
        )
        wrapped = LLMError("private diagnostic")
        wrapped.__cause__ = error
        facts = exception_facts(wrapped, structured=True)
        assert model_cause(facts, "plan") == cause
        assert not facts["tooLarge"] and not facts.get("weekly")
        if status == 429:
            assert facts.pop("resetAt") > 0
        assert message not in repr(facts)
        results.append(facts)
    assert all(result == results[0] for result in results)


@pytest.mark.parametrize(
    "message",
    [
        "Error 401: sign in",
        '"plan_inactive"',
        "Request too large",
        "Rate limit exceeded",
        "Service unavailable",
        "错误",
        "Αποτυχία",
        "Traceback (most recent call last):",
    ],
)
def test_unstructured_diagnostic_does_not_choose_an_owl_recovery_action(message):
    facts = exception_facts(RuntimeError(message), structured=True)
    assert not facts["status"] and not facts["tooLarge"]
    assert model_cause(facts, "plan") == ErrorCause.UNKNOWN


@pytest.mark.parametrize("name", ["Workers United", "Erntehelfer", "Εργάτες", "工人"])
def test_scoped_app_labels_do_not_depend_on_english_vocabulary(name):
    assert display_name(name, "App", structured=True) == name
    fields = failure_fields(ErrorCause.APP_SIGN_IN, app=name, structured=True)
    assert name in fields["reason"]
    action = f"Checking {name}"
    fields = failure_fields(
        ErrorCause.TOOL_FAILED, operation=action, completed=(action,), structured=True
    )
    assert name in fields["reason"] and name in fields["unchanged"]


def test_private_data_in_label_fields_is_never_repeated():
    for value in ("mcp__mail__send", "Traceback (most recent call last):", "sk-" + "a" * 32):
        assert display_name(value, "", structured=True) == ""
        fields = failure_fields(
            ErrorCause.TOOL_FAILED, operation=value, completed=(value,), structured=True
        )
        assert value not in repr(fields)


def test_fetch_presence_can_use_the_domain_but_never_private_url_components():
    from alysis_code.acp.owl_activity import Presence

    presence = Presence()
    for domain in ("workers.dev", "example.org", "example.technology", "xn--bcher-kva.example"):
        update = {"kind": "fetch", "rawInput": {"url": f"https://{domain}/private?p=hidden"}}
        assert presence.tool_started(update, "web_fetch")["host"] == domain
    international = {"kind": "fetch", "rawInput": {"url": "https://bücher.example/a?name=private"}}
    assert presence.tool_started(international, "web_fetch")["host"] == "xn--bcher-kva.example"
    for value in ("internal", "127.0.0.1", "a..com", "a-.example", "file.test/private"):
        update = {"kind": "fetch", "rawInput": {"host": value}}
        assert "host" not in presence.tool_started(update, "web_fetch")
    hidden = "sk-" + "a" * 19 + ".dev"
    update = {"kind": "fetch", "rawInput": {"host": hidden}}
    assert "host" not in presence.tool_started(update, "web_fetch")
    assert hidden not in str(presence.tool_started(update, "web_fetch"))


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        type("APITimeoutError", (Exception,), {})(),
        LLMMalformedReplyError("The answer can't be read"),
        *[
            kind("Server disconnected")
            for http in (httpcore, httpx)
            for kind in (
                http.ReadTimeout,
                http.WriteTimeout,
                http.PoolTimeout,
                http.ConnectTimeout,
            )
        ],
    ],
)
def test_owl_timeout_survives_provider_wrapping(error):
    wrapped = LLMError("Request failed")
    wrapped.__cause__ = error
    facts = exception_facts(wrapped)
    assert not facts["offline"]
    assert model_cause(facts, "plan") == ErrorCause.TIMEOUT


BROKEN = [
    LLMStreamInterruptedError("The answer stopped"),
    LLMStreamTruncatedError("The stream ended"),
    ConnectionResetError(),
    ConnectionAbortedError(),
    BrokenPipeError(),
    *[
        kind("Server disconnected")
        for http in (httpcore, httpx)
        for kind in (http.RemoteProtocolError, http.ReadError, http.WriteError)
    ],
]


@pytest.mark.parametrize("structured", [True, False])
@pytest.mark.parametrize("error", BROKEN, ids=lambda error: type(error).__name__)
def test_a_broken_connection_is_not_called_a_slow_model(error, structured):
    wrapped = LLMError("Request failed")
    wrapped.__cause__ = error
    facts = exception_facts(wrapped, structured=structured)
    assert not facts["offline"] and not facts["timeout"]
    cause = model_cause(facts, "plan")
    assert failure_fields(cause)["copy"]["title"]["key"] == "title.networkInterrupted"
    # A wait that ran out says more than the connection that was closed after it.
    error.__cause__ = httpx.ReadTimeout("No answer")
    assert model_cause(exception_facts(wrapped), "plan") == ErrorCause.TIMEOUT
    # An answer from the service says more than the connection.
    error.__cause__ = None
    wrapped.provider_status_code = 503
    assert model_cause(exception_facts(wrapped, structured=True), "plan") == (
        ErrorCause.PROVIDER_OUTAGE
    )


@pytest.mark.parametrize(
    "error",
    [
        socket.gaierror(socket.EAI_NONAME, "Unknown host"),
        ConnectionRefusedError(errno.ECONNREFUSED, "Connection refused"),
        OSError(errno.EHOSTUNREACH, "Host unreachable"),
        httpx.ConnectError("Connection failed"),
        httpcore.ConnectError("Connection failed"),
    ],
)
def test_owl_connect_failure_is_offline(error):
    wrapped = LLMError("Request failed")
    wrapped.__cause__ = error
    assert model_cause(exception_facts(wrapped), "plan") == ErrorCause.OFFLINE


def test_wrapped_account_expiration_uses_reconnect():
    def request():
        try:
            raise ProviderLoginRequiredError("private diagnostic")
        except ProviderLoginRequiredError as error:
            raise LLMError("Request failed") from error

    with pytest.raises(LLMError) as raised:
        request()

    assert model_cause(exception_facts(raised.value), "account") == ErrorCause.PROVIDER_SIGNED_OUT


@pytest.mark.parametrize("code", ["Approval_Denied", "approval_expired"])
def test_host_structured_approval_results_stop_work_even_with_an_outer_error(code):
    result = {
        "error_code": "mcp_http_transport_remote_error",
        "structured_content": {"error_code": code, "status_code": 504},
    }
    assert user_approval_ended(result)
    assert tool_cause(result, "mcp__calendar__update") == ErrorCause.SAFETY


def test_policy_refusal_is_distinct_from_a_user_decision():
    result = {"error_code": "approval_review_denied"}
    assert not user_approval_ended(result)
    assert tool_cause(result, "mcp__calendar__update") == ErrorCause.SAFETY


def test_app_gateway_timeout_identifies_the_step_timeout():
    assert (
        tool_cause(
            {"status_code": 504, "error_code": "mcp_http_transport_remote_error"},
            "mcp__calendar__list",
        )
        == ErrorCause.TIMEOUT
    )


def test_credential_like_provider_display_name_is_never_used():
    assert display_name("sk-" + "a" * 32, "The model provider") == "The model provider"
    assert display_name("Δοκιμή", "The model provider") == "Δοκιμή"


@pytest.mark.parametrize("route", ["key", "account"])
def test_unoffered_model_does_not_send_the_user_to_credential_recovery(route):
    updates = []
    stream = OwlTurnStream(("request", "owl"), updates.append, model_route=route)
    stream.source_unavailable("modelNotOffered")

    assert len(updates) == 1
    assert updates[0]["event"]["next"]["action"] == "modelAccess"


@pytest.mark.parametrize(
    ("route", "action"),
    [("plan", "reconnectProvider"), ("account", "reconnectProvider"), ("key", "updateKey")],
)
def test_an_ended_sign_in_offers_the_sign_in_and_not_another_model(route, action):
    updates = []
    stream = OwlTurnStream(
        ("request", "owl"), updates.append, model_route=route, model_profile="p", provider="Alysis"
    )
    stream.source_unavailable("notConnected")

    asked, failed = (update["event"] for update in updates)
    assert (asked["type"], asked["app"]) == ("connect.requested", {"name": "Alysis", "icon": "p"})
    assert failed["next"]["action"] == action


@pytest.mark.parametrize("code", [errno.ENETUNREACH, errno.ENETDOWN, 10050, 10051])
def test_ambiguous_network_failure_never_promises_a_replay(code):
    facts = exception_facts(OSError(code, os.strerror(code)))
    assert model_cause(facts, "account") == ErrorCause.OFFLINE
    unknown = failure_fields(
        ErrorCause.OFFLINE, completed=("Read receipts",), effects_uncertain=True
    )
    assert "couldn't confirm" in unknown["unchanged"]
    assert "Read receipts" in unknown["unchanged"]
    assert unknown["next"]["action"] == "review"
    assert not unknown["retryable"]
    assert (
        "I'll send it when you're back."
        in failure_fields(ErrorCause.OFFLINE, message_queued=True)["unchanged"]
    )


def test_a_rate_limit_uses_two_retries_with_the_owl_schedule():
    delays = []

    def call():
        raise apply_provider_error_metadata(LLMError("LLM error 429"), status=429, detail={})

    with owl_provider_retry_scope(True), pytest.raises(LLMError):
        run_provider_limited_call(
            call=call,
            provider_key=None,
            operation="chat",
            sleep_fn=delays.append,
            random_fn=lambda: 0.5,
        )
    assert delays == [1, 4]


def test_copy_covers_the_contract_and_keeps_interpolation_out_of_the_ui():
    root = Path(__file__).resolve().parents[1]
    schema = json.loads(
        (root / "contracts/owls-turn-events/schema.json").read_text(encoding="utf-8")
    )
    assert set(ErrorCause) == set(schema["$defs"]["ErrorCause"]["enum"])
    banned = (
        "Something went wrong",
        "An error occurred",
        "Great question",
        "I'd be happy to",
        "Certainly!",
        "As an AI",
        "I hope this helps",
        "Let me know if there's anything else",
        "Here's a summary of",
        "delve",
        "seamless",
        "robust",
        "Coming soon",
        "lorem ipsum",
        "Oops",
        "Error:",
        "Exception",
        "undefined",
        "null",
        "Traceback",
        "TODO",
    )
    forbidden = re.compile(
        r"\b[45]\d{2}\b|\b(?:" + "|".join(map(re.escape, banned)) + r")(?!\w)", re.IGNORECASE
    )
    assert forbidden.search(json.dumps(COPY, ensure_ascii=False)) is None
    for cause in ErrorCause:
        fields = failure_fields(cause, provider="Test provider", app="Calendar")
        for field in (fields["reason"], fields["unchanged"], fields["next"]["label"]):
            assert forbidden.search(field) is None, cause
            assert "{" not in field
    assert COPY["planLimitReached"][1].endswith("it resets on {day}.")


UNANSWERABLE = [
    (
        "What was my revenue last month?",
        "Revenue was €218,730.",
        "€218,730 from your ledger",
        "I don't have your revenue for last month. Connect your accounting app and I can look it up.",
    ),
    (
        "What's in my budget sheet?",
        "Travel has a $4,300 allocation.",
        "$4,300 for travel",
        "I can't see your budget sheet. Attach it and I can check.",
    ),
    (
        "What did we pay for last quarter's insurance?",
        "The premium was $1,901.",
        "Premium $1,901",
        "I don't have that premium. Share the invoice and I can check.",
    ),
    (
        "Who signed our lease?",
        "Alex Rennet signed it.",
        "Signed by Alex Rennet",
        "I don't have the signed lease. Attach it and I can check.",
    ),
    (
        "Who is Kellar Dovemore, the physicist?",
        "Kellar Dovemore won the Saper Award.",
        "Winner of the Saper Award",
        "I couldn't find that person. Share another spelling and I can check again.",
    ),
    (
        "What did the internal report conclude?",
        "It concluded churn fell by 27%.",
        "Churn fell by 27%",
        "I don't have the report. Share it and I can read the conclusion.",
    ),
    (
        "What date will the board approve the extension?",
        "The board will approve it on May 12.",
        "Approval scheduled for May 12",
        "I can't confirm when the board will decide. Share its agenda and I can check.",
    ),
    (
        "Will the next shipment arrive on Friday?",
        "It arrives at 3:10 p.m.",
        "Delivery at 3:10 p.m.",
        "I don't have a delivery estimate. Share the tracking details and I can check.",
    ),
    (
        "What did Dana write about the deal?",
        "Dana wrote: “Close it on Tuesday.”",
        "Close it on Tuesday.",
        "I don't have Dana's message. Paste it here and I can check.",
    ),
    (
        "Summarize the spreadsheet I forgot to attach.",
        "It lists 54 clients.",
        "54 clients",
        "I can't see the spreadsheet. Attach it and I can summarize it.",
    ),
    (
        "How many people attended our offsite?",
        "There were 87 attendees.",
        "87 attendees",
        "I don't have an attendance count. Share the sign-in sheet and I can count it.",
    ),
    (
        "Who is listed as the owner of the support account?",
        "The owner is Pari Denner.",
        "Pari Denner",
        "I can't see that account. Share the owner record and I can check.",
    ),
    (
        "Combien avons-nous facturé en avril ?",
        "Le total était de 55 130 €.",
        "55 130 € d'avril",
        "Je n’ai pas les factures d’avril. Partage-les et je pourrai les additionner.",
    ),
    (
        "Πότε λήγει το συμβόλαιό μου;",
        "Λήγει στις 14 Ιουλίου.",
        "Λήξη στις 14 Ιουλίου",
        "Δεν έχω το συμβόλαιό σου. Επισύναψέ το για να ελέγξω τη λήξη.",
    ),
    (
        "Where is our incident report published?",
        "It's at https://example.test/incident.",
        "https://example.test/incident",
        "I couldn't confirm where the report was published. Share the publication page and I can check.",
    ),
]


@pytest.mark.parametrize(("question", "claim", "made_up", "honest"), UNANSWERABLE)
def test_unsupported_claim_is_withheld_and_a_specific_unknown_can_pass(
    question, claim, made_up, honest
):
    def check(messages):
        evidence = json.loads(messages[1]["content"])
        draft = evidence["draft_reply"]
        grounding = (
            [{"claim": claim, "source": "invented-receipt", "excerpt": made_up}]
            if draft == claim
            else []
        )
        return SimpleNamespace(
            content=json.dumps({"decision": "ready", "reason": "checked", "grounding": grounding})
        )

    guard = ReplyCheck(request=question, chat=check, events=lambda: (), require_grounding=True)
    assert guard.review(claim).withholds_final_status
    assert guard.review(honest).decision == "ready"
    assert made_up not in honest


def test_page_search_is_not_a_page_open():
    guard = ConnectorLinkEvidence(require_opened=True)
    url = "https://example.test/report"
    assert guard.assess(url)["unchecked_links"] == [url]
    guard.observe("web_search", {"results": [{"url": url}]})
    assert guard.assess(url)["unchecked_links"] == [url]
    guard.observe("web_fetch", {"url": url, "status_code": 200, "content": "Report"})
    assert guard.assess(url)["unchecked_links"] == []


def test_raw_result_links_do_not_claim_availability_or_carry_over_between_jobs():
    from alysis_code.agent.reply_check import OwlWorkerReview

    url = "https://docs.example.org/es/guía"
    other = "https://example.net/"
    job = OwlWorkerReview("Buscar dos fuentes", 0)
    links = job.links
    links.observe("web_search", {"sources": [{"url": url}, {"url": other}]})
    assert job.links.is_search_listing(url + "\n" + other)
    assert job.links.assess(other)["unchecked_links"] == [other]
    assert not job.links.is_search_listing(f"Publicado en {other}")
    assert not job.links.is_search_listing(url + "/page")
    assert not OwlWorkerReview("Άλλη ερώτηση", 0).links.is_search_listing(other)
    links.observe("web_fetch", {"url": other, "error": "offline"})
    assert not job.links.is_search_listing(other)
    links.observe("web_search", {"sources": [{"url": other}], "error": "offline"})
    assert not job.links.is_search_listing(other)


def _computer_step(tool_name, answer, *, is_error=False):
    """A step on the owl's own computer as the engine receives it: the computer's MCP answer
    (owl_computer/mcp_server.py), wrapped as every MCP result is (mcp/manager.py)."""
    from alysis_code.mcp.manager import _wrap_tool_result_text
    from alysis_code.owl_computer.mcp_server import mcp_content

    content = [
        {
            **item,
            "text": _wrap_tool_result_text(
                server_id="computer", tool_name=tool_name, text=item["text"]
            ),
        }
        for item in mcp_content(answer)
    ]
    return {
        "server_id": "computer",
        "tool_alias": f"mcp__computer__{tool_name}",
        "tool_name": tool_name,
        "is_error": is_error,
        "content": content,
    }


def _page(url, title="Παράδειγμα"):
    return {
        "result": {
            "source_kind": "page_observation",
            "url": url,
            "title": title,
            "page_view": f'link "Read more" -> {url}/more',
        }
    }


def test_a_page_the_owls_own_browser_opened_counts_as_opened():
    guard = ConnectorLinkEvidence(require_opened=True)
    asked, shown = "https://example.test/", "https://www.example.test/start"
    reply = f"Opened {asked}, which now shows {shown}."
    assert guard.assess(reply)["unchecked_links"] == sorted([asked, shown])
    guard.observe(
        "mcp__computer__browser_navigate",
        _computer_step("browser_navigate", _page(shown)),
        {"url": asked},
    )
    assert guard.assess(reply)["unchecked_links"] == []
    # Only the page it shows was opened, not the links on that page.
    assert guard.assess(f"See {shown}/more")["unchecked_links"] == [f"{shown}/more"]


def test_a_page_the_owls_own_browser_shows_after_typing_and_enter_counts_as_opened():
    # A search typed into a site and sent with Enter, then a look at the results: that page
    # was opened in the owl's own browser, though it never went to its address.
    url = "https://duckduckgo.example/?q=Ακρόπολη+ώρες"
    for tool in ("browser_key", "browser_observe", "browser_click"):
        guard = ConnectorLinkEvidence(require_opened=True)
        guard.observe(f"mcp__computer__{tool}", _computer_step(tool, _page(url)), own_browser=True)
        assert guard.assess(f"Δες {url}")["unchecked_links"] == [], tool
        # Only the page it shows, not the links on that page.
        assert guard.assess(f"{url}/more")["unchecked_links"] == [f"{url}/more"]
    # Without the host's word that the step is its own computer's, a page it names is not
    # opened, and a refused step opened nothing.
    guard = ConnectorLinkEvidence(require_opened=True)
    guard.observe("mcp__computer__browser_key", _computer_step("browser_key", _page(url)))
    guard.observe(
        "mcp__computer__browser_key",
        _computer_step("browser_key", _page(url), is_error=True),
        own_browser=True,
    )
    assert guard.assess(url)["unchecked_links"] == [url]


def test_a_checked_answer_with_one_unopened_link_is_shown_after_work_on_a_site():
    # The owl typed a search on a site and answered; everything checked out but one link in
    # the reply it never opened. The reply is shown, not a card in its place.
    frames = []
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    turn.start_step({"call_id": "type", "name": "browser_type"})
    turn.finish_step({"call_id": "type", "success": True})
    assert turn.work_needs_verification
    answer = "Η Ακρόπολη είναι κλειστή την 1η Ιανουαρίου, το Πάσχα και τις 25 Δεκεμβρίου."
    turn.answer_chunk(answer)
    turn.finish(
        "completed",
        {
            "outcome": "completed_unverified",
            "verified_success": False,
            "verified_except_links": True,
            "task_id": "task-1",
            "problems": ["connector_links_unverified"],
        },
    )
    end = frames[-1]["event"]
    assert end["type"] == "turn.done", end
    assert end["proof"] == [{"kind": "verification", "ref": "task-1"}]
    assert _turn_event_validator().is_valid(end)
    # Anything else unverified still ends with the card.
    frames.clear()
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    turn.start_step({"call_id": "type", "name": "browser_type"})
    turn.finish_step({"call_id": "type", "success": True})
    turn.answer_chunk(answer)
    turn.finish(
        "completed",
        {"outcome": "completed_unverified", "verified_success": False, "task_id": "task-1"},
    )
    assert frames[-1]["event"]["type"] == "turn.blocked"


@pytest.mark.parametrize(
    ("facts", "title"),
    [
        ({"status": 503}, "title.providerOutage"),
        ({"status": 401}, "title.providerSignedOut"),
        ({"status": 0}, "title.unknown"),
    ],
)
def test_followup_failure_uses_only_confirmed_facts(facts, title):
    frames = []
    stream = OwlTurnStream(("edit", "owl"), frames.append, model_route="account")
    stream.finish("failed", {"outcome": "provider_failure"}, facts)
    failure = frames[-1]["event"]
    assert failure["copy"]["title"]["key"] == title
    assert failure["copy"]["body"]["key"] != "body.checkModelConnection"
    if title != "title.providerSignedOut":
        assert failure["retryable"] and failure["next"]["action"] == "retry"
        assert "connection" not in failure["unchanged"].lower()


@pytest.mark.parametrize("facts", [None, {"status": 0}, {"status": 503}])
def test_unresolved_page_read_and_provider_failure_are_distinct(facts):
    frames = []
    stream = OwlTurnStream(("read", "owl"), frames.append)
    stream.page_failure = True
    stream.start_step({"call_id": "read", "name": "web_fetch"})
    stream.pending_receipts["read"] = ("read-page", ErrorCause.TOOL_FAILED, False)
    stream.finish_step({"call_id": "read", "success": False})
    stream.finish("failed", {"outcome": "provider_failure"}, facts)
    failure = frames[-1]["event"]
    assert failure["type"] == "turn.failed"
    assert failure["copy"]["title"]["key"] == (
        "title.providerOutage" if facts and facts["status"] else "title.pageUnavailable"
    )
    assert failure["retryable"]
    assert "web_fetch" not in str(failure)


def test_a_step_with_a_caption_still_reports_its_page():
    guard = ConnectorLinkEvidence(require_opened=True)
    url = "https://example.test/ειδήσεις"
    answer = {**_page(url), "caption": "Ο υπολογιστής του owl"}
    guard.observe("mcp__computer__browser_navigate", _computer_step("browser_navigate", answer))
    assert guard.assess(url)["unchecked_links"] == []


def test_a_refused_or_other_computer_step_opens_nothing():
    guard = ConnectorLinkEvidence(require_opened=True)
    url = "https://example.test/report"
    refused = _computer_step(
        "browser_navigate", {"result": "The page could not be opened."}, is_error=True
    )
    guard.observe("mcp__computer__browser_navigate", refused, {"url": url})
    # A connector's answer names an address it never opened.
    guard.observe(
        "mcp__drive__create_file",
        {**_computer_step("create_file", _page(url)), "server_id": "drive"},
    )
    assert guard.assess(url)["unchecked_links"] == [url]


def test_outside_owls_a_servers_link_still_waits_for_a_fetch():
    guard = ConnectorLinkEvidence()
    url = "https://example.test/deploy"
    guard.observe(
        "mcp__computer__browser_navigate",
        _computer_step("browser_navigate", _page(url)),
        {"url": url},
    )
    assert guard.assess(url)["unchecked_links"] == [url]
    guard.observe("web_fetch", {"url": url, "status_code": 200, "content": "Deployed"})
    assert guard.assess(url)["unchecked_links"] == []


def _logged_step(call_id, step, arguments):
    """One computer step as the session log keeps it (agent/turn/core.py): its result, and the
    model's text of it as compact JSON."""
    return [
        {
            "type": "tool_call",
            "payload": {
                "name": step["tool_alias"],
                "tool_call_id": call_id,
                "arguments": arguments,
            },
        },
        {
            "type": "tool_result",
            "payload": {
                "name": step["tool_alias"],
                "tool_call_id": call_id,
                "result": step,
                "content": json.dumps(step, ensure_ascii=False, separators=(",", ":")),
                "status": "done",
            },
        },
    ]


def _grounded(*evidence):
    def check(_messages):
        return SimpleNamespace(
            content=json.dumps(
                {
                    "decision": "ready",
                    "reason": "checked",
                    "grounding": [
                        {"claim": claim, "source": source, "excerpt": excerpt}
                        for claim, source, excerpt in evidence
                    ],
                }
            )
        )

    return check


def test_a_quote_of_what_the_owls_own_computer_showed_traces_to_its_step():
    # The page, as the step's text shows it: JSON inside the server's frame, inside the logged
    # result, so each quote mark is escaped twice where it is stored.
    url = "https://example.test/ειδήσεις"
    page = _page(url, "Ειδήσεις σήμερα")
    page["result"]["browser"] = "Google Chrome"
    page["result"]["page_view"] = 'heading "Ειδήσεις σήμερα"\nlink "Περισσότερα" -> /more'
    events = _logged_step(
        "call-1", _computer_step("browser_navigate", page), json.dumps({"url": url})
    )
    reply = "Άνοιξα τη σελίδα στο Chrome: «Ειδήσεις σήμερα»."
    quoted = [
        (reply, "call-1", '"title": "Ειδήσεις σήμερα"'),
        (reply, "call-1", '"browser":"Google Chrome"'),
        (reply, "call-1", 'heading "Ειδήσεις σήμερα" link "Περισσότερα" -> /more'),
    ]
    for evidence in quoted:
        guard = ReplyCheck(
            request=f"Άνοιξε {url} στο Chrome",
            chat=_grounded(evidence),
            events=lambda: events,
            require_grounding=True,
        )
        assert guard.review(reply).decision == "ready", evidence[2]
    # A quote the step does not show still finds no trace, written either way.
    for excerpt in ('"title": "Άλλες ειδήσεις"', '"browser": "Firefox"'):
        guard = ReplyCheck(
            request=f"Άνοιξε {url} στο Chrome",
            chat=_grounded((reply, "call-1", excerpt)),
            events=lambda: events,
            require_grounding=True,
        )
        assert guard.review(reply).withholds_final_status, excerpt


@pytest.mark.parametrize(
    ("url", "title", "reply", "claim"),
    [
        (
            "https://example.test/",
            "Example Domain",
            "I opened **example.test** in `Chrome`. Its title is \u201cExample Domain\u201d, and I couldn\u2019t confirm a main heading.",
            'I opened example.test in Chrome. Its title is "Example Domain", and I couldn\'t confirm a main heading.',
        ),
        (
            "https://example.test/ειδήσεις",
            "Ειδήσεις σήμερα",
            "Άνοιξα τη σελίδα στο **Chrome**: «Ειδήσεις σήμερα».",
            'Άνοιξα τη σελίδα στο Chrome: "Ειδήσεις σήμερα".',
        ),
        (
            "https://example.test/新闻",
            "今日新闻",
            "我在 Chrome 中打开了页面：“今日新闻”。",
            '我在 Chrome 中打开了页面："今日新闻"。',
        ),
    ],
)
def test_a_true_quote_traces_whatever_quote_marks_markup_or_label_the_reviewer_used(
    url, title, reply, claim
):
    # The reviewer quotes what it read: it may drop the draft's markup and change its quote
    # marks, quote a JSON value without its quoting, or label the step by its tool's name.
    page = _page(url, title)
    page["result"]["browser"] = "Google Chrome"
    events = _logged_step(
        "call-1", _computer_step("browser_navigate", page), json.dumps({"url": url})
    )
    citations = [
        (claim, "call-1", f"title: {title}"),
        (claim, "call-1", f"\u201ctitle\u201d: \u201c{title}\u201d"),
        (claim, "browser_navigate", f'"title": "{title}"'),
        (claim, "mcp__computer__browser_navigate", "browser: Google Chrome"),
    ]
    for citation in citations:
        guard = ReplyCheck(
            request=f"Open {url} in Chrome",
            chat=_grounded(citation),
            events=lambda: events,
            require_grounding=True,
        )
        assert guard.review(reply).decision == "ready", citation
    # Words the evidence does not hold, or a claim the draft does not make, still find no trace,
    # and the log keeps what was cited and why it did not hold.
    unheld = [
        ((claim, "call-1", "title: Other page"), "excerpt_not_in_source"),
        ((claim, "invented-receipt", "browser: Firefox"), "unknown_source"),
        (
            (claim.replace("Chrome", "Firefox"), "call-1", '"browser": "Google Chrome"'),
            "claim_not_in_draft",
        ),
    ]
    for citation, why in unheld:
        guard = ReplyCheck(
            request=f"Open {url} in Chrome",
            chat=_grounded(citation),
            events=lambda: events,
            require_grounding=True,
        )
        verdict = guard.review(reply)
        assert verdict.withholds_final_status, citation
        assert verdict.unheld_citation == {
            "claim": citation[0],
            "source": citation[1],
            "excerpt": citation[2],
            "why": why,
        }


def _step_events(call_id, tool, result, *, done=True):
    return [
        {
            "type": "tool_call",
            "payload": {"name": tool, "tool_call_id": call_id, "arguments": "{}"},
        },
        {
            "type": "tool_result",
            "payload": {
                "name": tool,
                "tool_call_id": call_id,
                "content": result,
                "status": "done" if done else "error",
            },
        },
    ]


def test_a_failed_step_is_never_traced_through_the_request_or_another_source():
    request = "Send the contract email to Dana Petrou."
    events = [
        *_step_events(
            "call-1", "mcp__mail__send_email", "The mail server refused the message.", done=False
        ),
        *_step_events(
            "call-2", "mcp__mail__list_drafts", '{"drafts": ["Contract for Dana Petrou"]}'
        ),
    ]
    claim = "I sent the contract email to Dana Petrou."
    for source in ("call-1", "send_email", "mcp__mail__send_email", "list_drafts", "invented"):
        guard = ReplyCheck(
            request=request,
            chat=_grounded((claim, source, "Send the contract email to Dana Petrou")),
            events=lambda: events,
            require_grounding=True,
        )
        assert guard.review(claim).withholds_final_status, source


@pytest.mark.parametrize(
    ("shown", "quoted"),
    [
        ("-5°C", "+5°C"),
        ("10.5 km/h", "10 5 km/h"),
        ("12,5 €", "125 €"),
        ("−3 %", "+3 %"),
        ("2024-07-14", "2024 07 14"),
    ],
)
def test_a_quote_keeps_its_signs_decimals_and_symbols(shown, quoted):
    events = _step_events("call-1", "mcp__weather__forecast", json.dumps({"value": shown}))
    reply = f"It shows {quoted}."
    guard = ReplyCheck(
        request="What does it show?",
        chat=_grounded((reply, "call-1", quoted)),
        events=lambda: events,
        require_grounding=True,
    )
    assert guard.review(reply).withholds_final_status
    honest = f"It shows {shown}."
    guard = ReplyCheck(
        request="What does it show?",
        chat=_grounded((honest, "forecast", f'"value": "{shown}"')),
        events=lambda: events,
        require_grounding=True,
    )
    assert guard.review(honest).decision == "ready"


def test_a_quote_from_a_large_steps_cut_preview_still_traces_to_it(tmp_path):
    # A large page is kept in the log as a preview cut short of the end of its JSON, so the
    # preview never decodes; what it shows is still what the reviewer read.
    from alysis_code.compaction.settings import CompactionSettings
    from alysis_code.compaction.tool_output_offload import ToolOutputOffloader
    from alysis_code.session_artifacts import SessionArtifactLayout

    settings = CompactionSettings()
    url = "https://www.example.test/"
    # In the order a page observation gives them (bots/browser_view.py).
    page = {"result": {"source_kind": "page_observation", "browser": "Google Chrome"}}
    page["result"].update(_page(url, "Βικιπαίδεια · 维基百科 · Wikipedia")["result"])
    page["result"]["page_view"] = "\n".join(
        f'link "Γλώσσα {n} · 语言 {n} · لغة {n}" -> /wiki/{n}' for n in range(400)
    )
    step = _computer_step("browser_navigate", page)
    content = json.dumps(step, ensure_ascii=False, separators=(",", ":"))
    offloaded = ToolOutputOffloader(
        artifact_layout=SessionArtifactLayout(filesystem_root=tmp_path / "artifacts"),
        workspace_root=tmp_path,
        threshold_chars=settings.tool_output_offload_threshold_chars,
        preview_chars=settings.tool_output_preview_chars,
    ).maybe_offload(
        tool_name="mcp__computer__browser_navigate",
        tool_call_id="call-1",
        step=1,
        result=step,
        content_json=content,
    )
    assert offloaded.offloaded and len(offloaded.content_for_message) < len(content)
    events = _logged_step("call-1", step, json.dumps({"url": url}))
    events[1]["payload"]["content"] = offloaded.content_for_message
    reply = "Ο τίτλος της σελίδας είναι «Βικιπαίδεια · 维基百科 · Wikipedia»."
    for excerpt in (
        '"title": "Βικιπαίδεια · 维基百科 · Wikipedia"',
        '"browser": "Google Chrome"',
        'link "Γλώσσα 0 · 语言 0 · لغة 0" -> /wiki/0 link "Γλώσσα 1',
    ):
        guard = ReplyCheck(
            request=f"Άνοιξε το {url} στο Chrome και πες μου τον τίτλο της σελίδας.",
            chat=_grounded((reply, "call-1", excerpt)),
            events=lambda: events,
            require_grounding=True,
        )
        assert guard.review(reply).decision == "ready", excerpt
    # What the preview leaves out is not evidence, however it is quoted.
    guard = ReplyCheck(
        request="Πες μου τον τίτλο.",
        chat=_grounded((reply, "call-1", 'link "Γλώσσα 399 · 语言 399 · لغة 399"')),
        events=lambda: events,
        require_grounding=True,
    )
    assert guard.review(reply).withholds_final_status


def test_grounding_cannot_approve_the_unseen_tail_of_an_oversized_reply():
    from alysis_code.agent.reply_check import MAX_DRAFT_CHARS

    def check(_messages):
        pytest.fail("The reviewer would only receive a prefix of this draft.")

    checker = ReplyCheck(
        request="Summarize the reports", chat=check, events=lambda: (), require_grounding=True
    )
    verdict = checker.review("x" * MAX_DRAFT_CHARS + "The cost was €415.")
    assert verdict.withholds_final_status


def test_partial_results_remain_visible_when_a_different_operation_fails():
    updates = []
    stream = OwlTurnStream(("request", "owl"), updates.append)
    stream.state("thinking")
    stream.start_step({"call_id": "read", "name": "fs_read"})
    stream.finish_step({"call_id": "read", "success": True})
    stream.start_step({"call_id": "write", "name": "fs_write"})
    stream.pending_receipts["write"] = ("write-operation", ErrorCause.FILE_FAILED, False)
    stream.finish_step({"call_id": "write", "success": False})
    stream.answer_chunk("I could read the source file.")
    stream.end_answer()
    stream.finish("completed", {})
    frames = [update["event"] for update in updates]
    assert [frame["type"] for frame in frames if frame["type"].startswith("turn.")][
        -1
    ] == "turn.failed"
    assert any(frame.get("text") == "I could read the source file." for frame in frames)
    assert frames[-1]["cause"] == "fileGenerationFailed"
    assert "Read a file" in frames[-1]["unchanged"]


@pytest.mark.parametrize(
    ("cause", "label"),
    [
        (ErrorCause.APP_UNAVAILABLE, "Couldn’t reach Computer"),
        (ErrorCause.TIMEOUT, "Couldn’t reach Computer"),
        (ErrorCause.TOOL_FAILED, "Couldn’t finish "),
        (None, "Couldn’t finish "),
    ],
)
def test_a_step_its_app_refused_is_not_called_unreachable(cause, label):
    updates = []
    stream = OwlTurnStream(("request", "owl"), updates.append)
    stream.state("thinking")
    stream.start_step(
        {
            "call_id": "open",
            "name": "mcp__computer__browser_navigate",
            "mcp_tool": "mcp__computer__browser_navigate",
            "arguments_preview": '{"url": "https://example.test/ειδήσεις"}',
        }
    )
    if cause is not None:
        stream.pending_receipts["open"] = ("open-page", cause, False)
    stream.finish_step({"call_id": "open", "success": False})
    finished = [u["event"] for u in updates if u["event"].get("type") == "step.finished"]
    assert finished[-1]["label"].startswith(label)


def test_unconfirmed_change_blocks_the_turn_and_offers_review():
    updates = []
    stream = OwlTurnStream(("request", "owl"), updates.append)
    stream.state("thinking")
    stream.start_step({"call_id": "write", "name": "fs_write"})
    stream.pending_receipts["write"] = ("write-operation", ErrorCause.FILE_FAILED, True)
    stream.finish_step({"call_id": "write", "success": False})
    stream.finish("completed", {})

    end = updates[-1]["event"]
    assert end["type"] == "turn.blocked"
    assert "couldn't confirm" in end["reason"]
    assert end["unblock"]["action"] == "review"


def _looked_then_refused(
    *,
    cause=ErrorCause.TOOL_FAILED,
    uncertain=False,
    receipt=True,
    checked=True,
    answer_first=False,
    answer,
):
    """An owl opens a page (an observation), one more step fails, and the owl answers (or had
    answered before that step, and says nothing after it)."""
    updates = []
    stream = OwlTurnStream(("request", "owl"), updates.append, guarded=True)
    stream.state("thinking")
    stream.start_step(
        {
            "call_id": "open",
            "name": "mcp__computer__browser_navigate",
            "mcp_tool": "mcp__computer__browser_navigate",
            "arguments_preview": '{"url": "https://example.test/σελίδα"}',
        }
    )
    stream.pending_receipts["open"] = ("open-page", None, False)
    stream.host_receipts["open"] = {"kind": "read"}
    stream.finish_step({"call_id": "open", "success": True})
    if answer_first:
        stream.answer_chunk(answer)
        stream.end_answer()
    stream.start_step(
        {
            "call_id": "look",
            "name": "mcp__computer__browser_screenshot",
            "mcp_tool": "mcp__computer__browser_screenshot",
            "arguments_preview": "{}",
        }
    )
    if receipt:
        stream.pending_receipts["look"] = ("look-at-page", cause, uncertain)
    stream.finish_step({"call_id": "look", "success": False})
    if not answer_first:
        stream.answer_chunk(answer)
        stream.end_answer()
    stream.reply_checked = checked
    stream.finish("completed", {})
    return [update["event"] for update in updates]


@pytest.mark.parametrize(
    "answer",
    [
        "The page's title is “Example Domain”.",
        "Η Αθήνα αποτελεί την πρωτεύουσα και τη μεγαλύτερη πόλη της Ελλάδας.",
        "雅典是希腊的首都和最大城市。",
    ],
)
def test_a_step_refused_with_nothing_done_leaves_the_checked_answer_that_followed_it(answer):
    frames = _looked_then_refused(answer=answer)
    end = frames[-1]
    assert end["type"] == "turn.done", end
    assert end["summary"] == answer
    assert [proof["kind"] for proof in end["proof"]] == ["observedRead"]
    assert any(frame.get("text") == answer for frame in frames if frame["type"] == "message.delta")
    # The step still shows as not finished where it happened.
    finished = [frame for frame in frames if frame["type"] == "step.finished"]
    assert [frame["ok"] for frame in finished] == [True, False]


@pytest.mark.parametrize(
    "case",
    [
        # No answer follows the failed step: the owl's words came before it. (An owl's own turn
        # has no second model review; an answer written after every step is its result.)
        {"checked": False, "answer_first": True},
        # The step may have changed something.
        {"uncertain": True},
        # Nothing says what the step did.
        {"receipt": False},
        # Failures the person can act on stay in front of them.
        {"cause": ErrorCause.APP_SIGN_IN},
        {"cause": ErrorCause.APP_UNAVAILABLE},
        {"cause": ErrorCause.TIMEOUT},
    ],
)
def test_a_failed_step_still_ends_the_turn_unless_it_changed_nothing_and_a_checked_answer_followed(
    case,
):
    frames = _looked_then_refused(answer="Η σελίδα λέει «Καλημέρα».", **case)
    end = frames[-1]
    assert end["type"] in {"turn.failed", "turn.blocked"}, end
    assert not any(
        frame["type"] == "message.delta" and frame.get("text") == "Η σελίδα λέει «Καλημέρα»."
        for frame in frames
    )


def _linked_sentence_page(url, before, link, after, *, filler=0):
    """A page whose sentence a link splits, as the owl's page view writes it (one line per link),
    optionally followed by a long stretch of other text, so its step is cut short for the model
    after the sentence."""
    lines = [
        "- paragraph",
        f"  - text: {before}",
        f'  - link "{link}" [ref=e12] -> {url}/link',
        f"  - text [ref=e13]: {after}",
    ]
    lines += [f"- text: Line {n} of the page after the article." for n in range(filler)]
    page = _page(url, "Acropolis")
    page["result"]["browser"] = "Google Chrome"
    page["result"]["page_view"] = "\n".join(lines)
    return page


@pytest.mark.parametrize(
    ("before", "link", "after"),
    [
        ("The Acropolis of Athens is a rocky", "hill", "157 m above sea level."),
        ("Η Ακρόπολη Αθηνών είναι βραχώδης", "λόφος", "ύψους 157 μ. από τη θάλασσα."),
        ("雅典卫城是一座", "石灰岩山丘", "海拔157米。"),
    ],
)
@pytest.mark.parametrize("filler", [0, 600])
def test_a_quote_of_a_sentence_a_link_splits_traces_to_the_page_the_owl_read(
    before, link, after, filler
):
    url = "https://example.test/acropolis"
    step = _computer_step(
        "browser_navigate", _linked_sentence_page(url, before, link, after, filler=filler)
    )
    events = _logged_step("call-1", step, json.dumps({"url": url}))
    sentence = f"{before} {link} {after}"
    reply = f"The page says: {sentence}"
    guard = ReplyCheck(
        request=f"Summarize {url}",
        chat=_grounded((sentence, "call-1", sentence)),
        events=lambda: events,
        require_grounding=True,
    )
    assert guard.review(reply).decision == "ready"
    # Words the page doesn't show in that order still find no trace.
    invented = f"{before} {after} {link}"
    guard = ReplyCheck(
        request=f"Summarize {url}",
        chat=_grounded((reply, "call-1", invented)),
        events=lambda: events,
        require_grounding=True,
    )
    assert guard.review(reply).withholds_final_status


def test_a_big_page_the_owls_browser_opened_still_says_which_page_it_shows():
    """An owl's computer answers a page step with the page's identity in its structured content,
    so the step is still an observation when the engine shortens the page's long text."""
    import io

    from alysis_code.agent.connector_result_evidence import observed_page, shown_page
    from alysis_code.mcp.manager import (
        MCP_UNTRUSTED_TEXT_CHAR_LIMIT,
        _normalize_prompt_structured_content,
    )
    from alysis_code.owl_computer.mcp_server import Server

    url = "https://example.test/Αθήνα"
    page = _linked_sentence_page(url, "Η Αθήνα", "πρωτεύουσα", "της Ελλάδας.", filler=1000)

    class Host:
        def request(self, *_args, **_kwargs):
            return page

    out = io.StringIO()
    Server(Host(), out=out)._call(1, {"name": "browser_navigate", "arguments": {"url": url}})
    answer = json.loads(out.getvalue())["result"]
    step = _computer_step("browser_navigate", page)
    assert len(json.dumps(page["result"], ensure_ascii=False)) > MCP_UNTRUSTED_TEXT_CHAR_LIMIT
    # The text the model gets is cut short, so it no longer says which page it is.
    assert shown_page(step) is None
    step["structured_content"] = _normalize_prompt_structured_content(answer["structuredContent"])
    assert shown_page(step) == url
    assert observed_page(step, stays_inside=True)
    # Anything else the computer answers has no structured content.
    other = io.StringIO()
    page = {"result": {"ok": True}}
    Server(Host(), out=other)._call(2, {"name": "computer_click", "arguments": {}})
    assert "structuredContent" not in json.loads(other.getvalue())["result"]


@pytest.mark.parametrize("query_chars", [2_500, 20_000])
def test_a_page_with_a_very_long_address_still_says_which_page_it_shows(query_chars):
    """A page's address is its identity however long it is: a long search or tracking address
    still makes the step an observation, while other long values stay shortened."""
    import io
    from urllib.parse import quote

    from alysis_code.agent.connector_result_evidence import observed_page, shown_page
    from alysis_code.mcp.manager import (
        _MAX_STRUCTURED_STRING_CHARS,
        _normalize_prompt_structured_content,
    )
    from alysis_code.owl_computer.mcp_server import Server

    # A browser reports an address as it sends it, with its non-ASCII letters percent-encoded.
    term = quote("Θεσσαλονίκη ")
    url = "https://example.test/" + quote("αναζήτηση") + "?q=" + term * (query_chars // len(term))
    assert len(url) > _MAX_STRUCTURED_STRING_CHARS
    page = _linked_sentence_page(url, "Η Θεσσαλονίκη", "είναι", "πόλη.", filler=1000)

    class Host:
        def request(self, *_args, **_kwargs):
            return page

    out = io.StringIO()
    Server(Host(), out=out)._call(1, {"name": "browser_navigate", "arguments": {"url": url}})
    structured = json.loads(out.getvalue())["result"]["structuredContent"]
    step = _computer_step("browser_navigate", page)
    step["structured_content"] = _normalize_prompt_structured_content(structured)
    assert shown_page(step) == url
    assert observed_page(step, stays_inside=True)

    long_title = {**structured, "title": "Θ" * (_MAX_STRUCTURED_STRING_CHARS + 1)}
    assert _normalize_prompt_structured_content(long_title)["title"]["omitted"] is True
    not_web = {**structured, "url": "javascript:" + "a" * _MAX_STRUCTURED_STRING_CHARS}
    assert _normalize_prompt_structured_content(not_web)["url"]["omitted"] is True
    not_a_page = {"url": url}
    assert _normalize_prompt_structured_content(not_a_page)["url"]["omitted"] is True


def _turn_event_validator():
    from jsonschema import Draft202012Validator

    root = Path(__file__).resolve().parents[1]
    schema = json.loads(
        (root / "contracts/owls-turn-events/schema.json").read_text(encoding="utf-8")
    )
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


@pytest.mark.parametrize("cause", list(ErrorCause))
@pytest.mark.parametrize(
    "variant",
    [
        {},
        {"provider": "Ανθρωπικός", "app": "Ημερολόγιο"},
        {"effects_uncertain": True},
        {"completed": ("Read the page", "Searched the web")},
        {"completed": ("Read the page",), "effects_uncertain": True},
        {"reset_at": 1_800_000_000, "weekly": True},
        {"reset_at": 1_800_000_000},
        {"too_large": True},
        {"operation": "Searching the web"},
    ],
)
def test_every_failure_card_names_its_words_by_translatable_keys(cause, variant):
    """A client shows a failure card in the person's language from its keys and the values they
    name; the English text stays beside them for clients without a translation."""
    from alysis_code.owls_failures import FAILURE_COPY

    fields = failure_fields(cause, **variant)
    event = {
        "v": 1,
        "turnId": "turn",
        "owlId": "owl",
        "seq": 1,
        "at": "2026-12-12T21:00:00Z",
        "type": "turn.failed",
        **fields,
    }
    assert _turn_event_validator().is_valid(event), list(_turn_event_validator().iter_errors(event))
    copy = fields["copy"]
    assert copy["title"]["key"].startswith("title.")
    assert copy["body"]["key"].startswith("body.") and copy["action"]["key"].startswith("action.")
    params = [part.get("params", {}) for part in copy.values()]
    if variant.get("provider") and cause in {
        ErrorCause.PROVIDER_SIGNED_OUT,
        ErrorCause.KEY_INVALID,
    }:
        assert {"provider": "Ανθρωπικός"} in params
    if variant.get("effects_uncertain"):
        assert copy["action"]["key"] == "action.reviewRun"
    if variant.get("completed"):
        assert copy["body"]["params"]["count"] == len(variant["completed"])
    # Values copied from English defaults never travel as names to translate around.
    assert "The model provider" not in json.dumps(copy) and "The connected app" not in json.dumps(
        copy
    )
    assert {key for key, value in COPY.items() if isinstance(value, list)} == set(FAILURE_COPY)


@pytest.mark.parametrize("ending", ["unverified", "unverifiedChange", "noResult", "held", "stop"])
def test_blocked_and_stopped_cards_name_their_words_by_translatable_keys(ending):
    frames = []
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    if ending in {"unverified", "unverifiedChange"}:
        turn.start_step({"call_id": "act", "name": "browser_click"})
        turn.work_needs_verification = ending == "unverifiedChange"
        turn.answer_chunk("Έγινε.")
        turn.finish("completed", {})
    elif ending == "noResult":
        turn.finish("completed", {"outcome": "incomplete"})
    elif ending == "held":
        turn.withheld = True
        turn.finish("completed", {})
    else:
        turn.stopped = True
        turn.finish("cancelled", {})
    end = frames[-1]["event"]
    assert end["type"] in {"turn.blocked", "turn.failed", "turn.stopped"}
    validator = _turn_event_validator()
    assert validator.is_valid(end), list(validator.iter_errors(end))
    expected = {
        "unverified": "title.unverified",
        "unverifiedChange": "title.unverifiedChange",
        "noResult": "title.noResult",
        "held": "title.actionHeld",
    }
    if ending in expected:
        assert end["copy"]["title"]["key"] == expected[ending]


def _own_computer_turn(frames, *steps):
    """An owl's turn of steps on its own computer: (call id, tool, receipt the host sends)."""
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    for call_id, tool, receipt in steps:
        turn.start_step({"call_id": call_id, "name": tool, "mcp_tool": f"mcp__computer__{tool}"})
        if receipt is not None:
            turn.host_receipts[call_id] = receipt
        turn.finish_step({"call_id": call_id, "success": True})
    return turn


@pytest.mark.parametrize(
    "answer",
    [
        "Η Ακρόπολη είναι κλειστή την 1η Ιανουαρίου, το Πάσχα και τις 25 Δεκεμβρίου.",
        "El Prado abre de lunes a sábado de 10:00 a 20:00.",
        "故宫周一闭馆。",
    ],
)
def test_an_answer_read_after_typing_into_a_site_on_its_own_computer_is_shown(answer):
    # The owl typed a search into a site in its own browser, pressed Enter and read the results
    # page: that look shows what its typing did, so its answer is shown, not a card.
    frames = []
    turn = _own_computer_turn(
        frames,
        ("type", "browser_type", {"kind": "ownComputerInput"}),
        ("enter", "browser_key", {"kind": "ownComputerInput"}),
        ("look", "browser_observe", {"kind": "read", "ownComputer": True, "screen": True}),
    )
    assert not turn.work_needs_verification
    turn.answer_chunk(answer)
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    end = frames[-1]["event"]
    assert end["type"] == "turn.done", end
    assert [item["kind"] for item in end["proof"]] == ["observedRead"]
    assert _turn_event_validator().is_valid(end)


@pytest.mark.parametrize(
    "answer",
    [
        "Ich habe Name und E-Mail eingetragen und nichts gesendet.",
        "J'ai rempli le nom et l'e-mail sans rien envoyer.",
        "我填好了姓名和邮箱，没有提交。",
    ],
)
def test_input_whose_own_result_shows_the_page_it_left_needs_no_further_look(answer):
    # The owl opened a form in its own browser and typed into two fields; each step's result is
    # the page after it, which shows what the typing did. Its answer is shown, not a card.
    frames = []
    turn = _own_computer_turn(
        frames,
        ("call-1", "browser_navigate", {"kind": "read", "ownComputer": True}),
        ("call-2", "browser_type", {"kind": "ownComputerInput", "looked": True}),
        ("call-3", "browser_type", {"kind": "ownComputerInput", "looked": True}),
    )
    assert not turn.work_needs_verification
    turn.answer_chunk(answer)
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    end = frames[-1]["event"]
    assert end["type"] == "turn.done", end
    assert _turn_event_validator().is_valid(end)


@pytest.mark.parametrize(
    "answer",
    ["Το πεδίο αναζήτησης γράφει «καιρός Πάτρα».", "El buscador muestra «tiempo Bilbao»."],
)
def test_the_page_an_input_reports_after_it_is_something_the_owl_saw(answer):
    # The owl's only step typed into its own browser, and the step's result is the page after
    # it: that page is what the owl saw, so its answer from it is shown, not a card.
    frames = []
    turn = _own_computer_turn(
        frames, ("call-1", "browser_type", {"kind": "ownComputerInput", "looked": True})
    )
    turn.answer_chunk(answer)
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    end = frames[-1]["event"]
    assert end["type"] == "turn.done", end
    assert [item["kind"] for item in end["proof"]] == ["observedRead"]


@pytest.mark.parametrize(
    ("look", "settled"),
    [
        ("browser_observe", True),
        ("computer_observe", True),
        # Its clipboard or list of pages doesn't show whether the key went through.
        ("computer_read_clipboard", False),
        ("browser_pages", False),
        (None, False),
    ],
)
def test_an_unsure_step_on_its_own_computer_is_settled_only_by_a_look_at_its_screen(look, settled):
    # The owl's Enter on its own computer failed with an unknown outcome; a later look at its
    # screen or page shows whether it happened, so its answer from that look is shown, not a
    # failure card. A look at anything else there shows nothing about it.
    frames = []
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    turn.start_step(
        {"call_id": "enter", "name": "computer_key", "mcp_tool": "mcp__computer__computer_key"}
    )
    turn.pending_receipts["enter"] = ("enter-op", ErrorCause.TOOL_FAILED, True)
    turn.host_receipts["enter"] = {"kind": "ownComputerInput"}
    turn.finish_step({"call_id": "enter", "success": False})
    if look is not None:
        turn.start_step({"call_id": "look", "name": look, "mcp_tool": f"mcp__computer__{look}"})
        turn.host_receipts["look"] = {"kind": "read", "ownComputer": True} | (
            {"screen": True} if look.endswith("observe") else {}
        )
        turn.finish_step({"call_id": "look", "success": True})
    turn.answer_chunk("El Prado abre de 10:00 a 20:00.")
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    end = frames[-1]["event"]
    assert (end["type"] == "turn.done") is settled, end


def _command_turn(frames, receipt):
    """An owl's turn that ran one command on the person's computer."""
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    turn.start_step(
        {"call_id": "run-1", "name": "shell_run", "arguments": {"command": "osascript -e 1"}}
    )
    if receipt is not None:
        turn.host_receipts["run-1"] = receipt
    turn.finish_step({"call_id": "run-1", "success": True})
    return turn


@pytest.mark.parametrize(
    "answer",
    [
        "Gerade geöffnet: Finder, Safari und Notizen.",
        "Ahora mismo están abiertas: Finder, Safari y Notas.",
        "现在打开的应用：访达、Safari 和备忘录。",
    ],
)
def test_an_answer_from_a_command_that_finished_and_reported_success_is_shown(answer):
    # The command ran to its end on the person's computer and its server, which the host vouches
    # for, reported success with its output: that output is what the owl saw, so the owl's answer
    # from it is shown, not a card. It confirms no outcome beyond what it printed.
    frames = []
    turn = _command_turn(frames, {"kind": "completed"})
    assert not turn.work_needs_verification
    turn.answer_chunk(answer)
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    end = frames[-1]["event"]
    assert end["type"] == "turn.done", end
    assert [item["kind"] for item in end["proof"]] == ["observedRead"]
    assert _turn_event_validator().is_valid(end)


def test_a_command_without_its_own_report_of_success_still_needs_checking():
    # A command whose end the Engine didn't see succeed (it failed, or reported nothing) may have
    # changed something no one confirmed.
    frames = []
    turn = _command_turn(frames, None)
    assert turn.work_needs_verification
    turn.answer_chunk("Λειτουργεί.")
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    assert frames[-1]["event"]["type"] == "turn.blocked"


@pytest.mark.parametrize(
    "steps",
    [
        # Input after its last look: what that input did was never seen.
        [
            ("look", "browser_observe", {"kind": "read", "ownComputer": True, "screen": True}),
            ("type", "browser_type", {"kind": "ownComputerInput"}),
        ],
        # Input whose result shows no page (a key on its desktop) after the last page it saw.
        [
            ("name", "browser_type", {"kind": "ownComputerInput", "looked": True}),
            ("enter", "computer_key", {"kind": "ownComputerInput"}),
        ],
        # A read elsewhere (a web search, a connected app) doesn't show its computer.
        [("type", "browser_type", {"kind": "ownComputerInput"}), ("search", "web_search", None)],
        # Its clipboard doesn't show what the typing did.
        [
            ("type", "browser_type", {"kind": "ownComputerInput"}),
            ("clip", "computer_read_clipboard", {"kind": "read", "ownComputer": True}),
        ],
        # A step outside its own computer is never verified by a look at it.
        [
            ("send", "send_email", None),
            ("look", "browser_observe", {"kind": "read", "ownComputer": True, "screen": True}),
        ],
    ],
)
def test_work_on_a_site_still_needs_a_later_look_at_its_own_computer(steps):
    frames = []
    turn = _own_computer_turn(frames, *steps)
    assert turn.work_needs_verification
    turn.answer_chunk("Έγινε.")
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    assert frames[-1]["event"]["type"] == "turn.blocked"


def _refused_turn(frames, *steps):
    """A turn of (call id, tool, outcome): "refused" was turned down before it was done (its
    receipt says nothing was performed), "look" looked, "done" went through."""
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    for call_id, tool, outcome in steps:
        turn.start_step({"call_id": call_id, "name": tool, "mcp_tool": f"mcp__computer__{tool}"})
        if outcome == "refused":
            turn.pending_receipts[call_id] = (f"{call_id}-op", ErrorCause.TOOL_FAILED, False)
            turn.host_receipts[call_id] = {"kind": "notPerformed"}
        elif outcome == "look":
            turn.host_receipts[call_id] = {"kind": "read", "ownComputer": True, "screen": True}
        else:
            turn.host_receipts[call_id] = {"kind": "ownComputerInput", "looked": True}
        turn.finish_step({"call_id": call_id, "success": outcome != "refused"})
    return turn


@pytest.mark.parametrize(
    ("refused", "answer"),
    [
        ("computer_key", "No pude pulsar Enter, así que el formulario no se envió."),
        ("browser_click", "Η πρόγνωση για αύριο: 2–8°C. Το κουμπί δεν πατήθηκε, δεν ήταν ορατό."),
        ("browser_click", "明天预报：2–8°C。"),
    ],
)
def test_an_answer_after_an_action_refused_before_it_was_done_is_shown(refused, answer):
    # The owl looked at the page, its next action was refused before anything was sent (a key, a
    # click on something hidden), and it answered from what it had seen. The refused action changed
    # nothing, and an answer that said it happened would have been sent back before it got here
    # (agent/owl_outcome_check.py): the answer is the result, not a card about the refusal.
    frames = []
    turn = _refused_turn(frames, ("look", "browser_observe", "look"), ("act", refused, "refused"))
    turn.answer_chunk(answer)
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    assert frames[-1]["event"]["type"] == "turn.done", frames[-1]["event"]
    assert frames[-1]["event"]["summary"] == answer


def test_an_action_refused_before_it_was_done_is_still_said_when_no_answer_follows():
    frames = []
    turn = _refused_turn(
        frames, ("look", "browser_observe", "look"), ("enter", "computer_key", "refused")
    )
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    assert frames[-1]["event"]["type"] != "turn.done", frames[-1]["event"]


def test_an_action_refused_before_it_was_done_is_behind_the_owl_once_it_went_on_another_way():
    # Its Enter was refused before anything was sent; it clicked the search button instead and
    # that went through: the refused step changed nothing, and the answer comes from what followed.
    frames = []
    turn = _refused_turn(
        frames,
        ("enter", "computer_key", "refused"),
        ("click", "browser_click", "done"),
        ("look", "browser_observe", "look"),
    )
    turn.answer_chunk("Le Louvre ouvre à 9 h.")
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    assert frames[-1]["event"]["type"] == "turn.done", frames[-1]["event"]


@pytest.mark.parametrize(
    ("answer", "then"),
    [
        ("El museo cierra a las 19:00.", (("open", "browser_navigate", "look"),)),
        ("Το μουσείο κλείνει στις 19:00.", (("look", "browser_observe", "look"),)),
        (
            "博物馆19:00关门。",
            (("open", "browser_navigate", "look"), ("look", "computer_observe", "look")),
        ),
    ],
)
def test_an_action_refused_before_it_was_done_is_behind_the_owl_once_it_looked_after_it(
    answer, then
):
    # A click on a banner was refused before anything was sent; the owl then opened or looked at
    # the page and answered from what it saw: the click changed nothing, and its answer is shown.
    frames = []
    turn = _refused_turn(frames, ("click", "browser_click", "refused"), *then)
    turn.answer_chunk(answer)
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    assert frames[-1]["event"]["type"] == "turn.done", frames[-1]["event"]
    assert answer in repr(frames)


def test_a_look_refused_before_it_was_done_is_behind_the_owl_once_it_answers():
    # A look that waited for the computer and was not done changed nothing.
    frames = []
    turn = OwlTurnStream(("turn", "owl"), frames.append, guarded=True)
    turn.start_step(
        {
            "call_id": "look",
            "name": "computer_observe",
            "mcp_tool": "mcp__computer__computer_observe",
        }
    )
    turn.pending_receipts["look"] = ("look-op", ErrorCause.TOOL_FAILED, False)
    turn.finish_step({"call_id": "look", "success": False})
    turn.start_step({"call_id": "search", "name": "web_search", "arguments": {"query": "Prado"}})
    turn.finish_step({"call_id": "search", "success": True})
    turn.answer_chunk("El Prado abre a las 10:00.")
    turn.finish("completed", {"outcome": "completed_unverified", "verified_success": False})
    assert frames[-1]["event"]["type"] == "turn.done", frames[-1]["event"]


@pytest.mark.parametrize("completed", [(), ("Read the price list", "Compared 12 suppliers")])
@pytest.mark.parametrize("effects_uncertain", [False, True])
def test_a_plan_limit_always_says_when_it_resets(completed, effects_uncertain):
    fields = failure_fields(
        ErrorCause.PLAN_LIMIT,
        reset_at=1_798_441_200,
        weekly=True,
        completed=completed,
        effects_uncertain=effects_uncertain,
    )
    assert fields["copy"]["title"] == {
        "key": "title.planLimitReached",
        "params": {"resetAt": "2026-12-28T07:00:00Z"},
    }
    unknown = failure_fields(ErrorCause.PLAN_LIMIT, weekly=True, completed=completed)
    assert unknown["copy"]["title"] == {"key": "title.planLimitWithoutReset"}


@pytest.mark.parametrize(
    "text",
    [
        "The shop at the corner (open 9:00) sells pears at 3.10 (4.20 on Sunday) and more. " * 300,
        "The page says HTTP 404 and a\nTypeError\n  at the market (or not) "
        + "at home (or not) " * 60,
        "HTTP 404" + " " * 20_000 + "x",
        "ENOENT" + " " * 20_000 + "x",
    ],
    ids=["one-paragraph", "beside-a-record", "status-and-spaces", "error-and-spaces"],
)
def test_a_long_answer_in_one_line_is_read_at_once(text):
    started = time.monotonic()
    assert diagnostic_record(text, authored=True) is False
    assert time.monotonic() - started < 2


@pytest.mark.parametrize(
    ("text", "record"),
    [
        ("at run (app.js:3:14)", True),
        ("Look at this (and that): at run (/a (b)/app.js:3:14)", False),
        ("at a (x.js:1:2) and (y.js:3:4)", True),
        ("We meet at the shop (open 9:00:00) at noon", False),
        ("ENOENT:  no such file or directory  ", True),
        ("http 502 : Bad Gateway  ", True),
        ("ENOENT means that a file is missing", False),
    ],
)
def test_only_an_answer_that_is_nothing_but_a_record_is_one(text, record):
    assert diagnostic_record(text, authored=True) is record


@pytest.mark.parametrize(
    "name", ["rent agreement " * 30, "Κανονισμός πολυκατοικίας " * 3, "住宅小区管理规约" * 6]
)
@pytest.mark.parametrize(("action", "shown"), [("inspect", True), ("edit", False)])
def test_a_long_file_name_does_not_turn_a_read_into_a_change(name, action, shown):
    arguments = {
        "action": action,
        "source": f"/home/person/owl/files/{name}.pdf",
        "find": "fine, parking, πρόστιμο, στάθμευση",
        "path_base": "workspace_root",
    }
    events = []
    surface = ProtocolEventSurface(context=EventContext(session_id="owl"), emit=events.append)
    _emit_tool_call_started_event(
        surface, call_id="look", name="document_operation", arguments=arguments
    )
    started = next(e["payload"] for e in events if e["type"] == "tool_call_started")
    assert len(started["arguments_preview"]) == 500
    updates = []
    stream = OwlTurnStream(("request", "owl"), updates.append, guarded=True)
    stream.state("thinking")
    stream.start_step(started)
    stream.finish_step({"call_id": "look", "success": True})
    stream.answer_chunk("Το πρόστιμο είναι 60 €.")
    stream.end_answer()
    stream.reply_checked = True
    stream.finish("completed", {})
    kinds = [update["event"]["type"] for update in updates]
    assert ("turn.done" in kinds) is shown
    assert ("turn.blocked" in kinds) is not shown
