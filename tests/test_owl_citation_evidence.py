from __future__ import annotations

import pytest

from alysis_code.agent.connector_result_evidence import ConnectorLinkEvidence
from alysis_code.run_outcome import task_outcome_notice, task_outcome_record

SUMMARY = "https://www.nobelprize.org/prizes/literature/2023/summary/"
ANNOUNCEMENT = "https://www.nobelprize.org/prizes/literature/2023/press-release/"
SHORT_LINK = "https://example.org/prize"


def _outcome(evidence: ConnectorLinkEvidence, answer: str):
    return task_outcome_record(
        exit_code=0,
        reason="completed",
        state={"connector_link_evidence": evidence.assess(answer)},
    )


@pytest.mark.parametrize(
    ("opened", "checked"),
    [(SUMMARY, True), (ANNOUNCEMENT, False), (None, False)],
    ids=["exact-page", "another-page-on-same-site", "search-only"],
)
def test_owl_citation_keeps_page_evidence_without_a_blanket_notice(opened, checked):
    links = ConnectorLinkEvidence(require_opened=True)
    links.observe("web_search", {"sources": [{"url": SUMMARY}]})
    if opened:
        links.observe("web_fetch", {"url": opened, "status_code": 200, "content": "Prize details"})

    outcome = _outcome(links, f"See the [2023 literature prize]({SUMMARY}).")
    assert task_outcome_notice(outcome, owl=True) == ""
    assert outcome["connector_link_evidence"] == {
        "fetched_links": [SUMMARY] if checked else [],
        "unchecked_links": [] if checked else [SUMMARY],
        "proves_requested_outcome": False,
    }
    assert outcome["problems"] == ([] if checked else ["connector_links_unverified"])
    assert not outcome["verified_success"]


def test_owl_redirect_credits_only_the_request_and_destination_of_a_successful_read():
    links = ConnectorLinkEvidence(require_opened=True)
    receipt = {"url": SHORT_LINK, "final_url": SUMMARY, "status_code": 200, "content": "Prize"}
    answer = f"[Original]({SHORT_LINK}), [summary]({SUMMARY}) and [announcement]({ANNOUNCEMENT})."
    links.observe("web_fetch", receipt)
    outcome = _outcome(links, answer)
    assert task_outcome_notice(outcome, owl=True) == ""
    evidence = outcome["connector_link_evidence"]
    assert evidence["fetched_links"] == sorted([SHORT_LINK, SUMMARY])
    assert evidence["unchecked_links"] == [ANNOUNCEMENT]

    links.observe("web_fetch", {**receipt, "status_code": 404, "content": "Not found"})
    failed = _outcome(links, answer)
    assert failed["connector_link_evidence"]["fetched_links"] == []
    assert failed["connector_link_evidence"]["unchecked_links"] == sorted(
        [SHORT_LINK, SUMMARY, ANNOUNCEMENT]
    )
    assert task_outcome_notice(failed, owl=True) == ""


def test_owl_unchecked_citation_does_not_hide_an_independent_failure():
    failure = {"problems": ["verification_failed"]}
    mixed = {"problems": ["connector_links_unverified", "verification_failed"]}
    expected = task_outcome_notice(failure, owl=True)
    assert expected
    assert task_outcome_notice(mixed, owl=True) == expected
    assert task_outcome_notice(mixed) != expected
