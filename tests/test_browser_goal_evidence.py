"""Goal evidence for the managed browser: assertions are checked against a fresh host read.

These cases covered ``observed_facts`` from the Computer Use tests. The managed browser
still uses it (``embedded_browser_snapshot`` with ``assertions``), so they live here now.
"""

import pytest
from test_embedded_browser_visual import visual_cfg

from alysis_code.agent.observed_facts import observed_facts
from alysis_code.agent_loop import create_session


@pytest.mark.parametrize(
    "name,value", [("Τίτλος", "Καλημέρα"), ("名前", "研究"), ("الاسم", "مرحبا"), ("Итог", "347")]
)
def test_goal_facts_are_unicode_exact_and_do_not_certify_task_completion(name, value):
    fact = {"role": "textbox", "name": name, "property": "value", "expected": value}
    state = {
        "snapshot_id": "fresh",
        "elements": [{"role": "textbox", "name": name, "value": value}],
    }
    result = observed_facts(state, [fact])
    assert result["status"] == "satisfied"
    assert result["goal_completion"] == "not_certified"
    assert observed_facts({**state, "elements": []}, [fact])["status"] == "inconclusive"
    assert (
        observed_facts({**state, "elements": state["elements"] * 2}, [fact])["status"]
        == "inconclusive"
    )
    assert (
        observed_facts(
            {**state, "elements": [{**state["elements"][0], "value": "different"}]}, [fact]
        )["status"]
        == "not_satisfied"
    )
    assert (
        observed_facts({**state, "elements": [{**state["elements"][0], "secure": True}]}, [fact])[
            "status"
        ]
        == "inconclusive"
    )


def test_fact_payload_stays_bounded():
    fact = {"role": "textbox", "name": "Name", "property": "value", "expected": "Done"}
    state = {
        "snapshot_id": "fresh",
        "elements": [{"role": "textbox", "name": "Name", "value": {"unexpected": "data"}}],
    }
    result = observed_facts(state, [fact])
    assert result["status"] == "inconclusive"
    assert "unexpected" not in str(result)


def test_partial_tree_can_prove_a_readable_fact_but_never_a_truncated_prefix():
    fact = {"role": "textbox", "name": "研究結果", "property": "value", "expected": "a" * 500}
    node = {"role": "textbox", "name": "研究結果", "value": "a" * 500}
    state = {
        "snapshot_id": "fresh",
        "elements": [node],
        "incomplete": True,
        "coverage": {"complete": False, "scope": "subtree"},
    }
    result = observed_facts(state, [fact])
    assert result["status"] == "satisfied"
    assert result["observation_incomplete"] is True
    assert result["goal_completion"] == "not_certified"


def test_embedded_goal_assertions_use_new_host_snapshot_without_forwarding_model_predicates(
    tmp_path,
):
    calls = []
    state = {
        "tab_id": "tab",
        "snapshot_id": "fresh",
        "url": "https://example.test/",
        "title": "Fixture",
        "text": "",
        "links": [],
        "next_offset": None,
        "elements": [{"ref": "observed-name", "role": "textbox", "name": "名前", "value": "研究"}],
        "viewport": {"width": 800, "height": 600},
    }

    def host(action, args):
        calls.append((action, args))
        return state

    session = create_session(
        cfg=visual_cfg(),
        root=tmp_path,
        mode="auto",
        yes=True,
        no_log=True,
        api_key_override="fixture",
        host_action_capabilities=("browser.snapshot",),
        max_steps=3,
        host_action_handler=host,
    )
    try:
        result = session.tools["embedded_browser_snapshot"].run(
            {
                "tab_id": "tab",
                "assertions": [
                    {"role": "textbox", "name": "名前", "property": "value", "expected": "研究"}
                ],
            }
        )
        # The model's predicate is not sent to the host; the engine compares a fresh read.
        assert calls == [("browser.snapshot", {"tab_id": "tab"})]
        assert result["goal_evidence"]["status"] == "satisfied"
        assert result["goal_evidence"]["goal_completion"] == "not_certified"
    finally:
        session.close()
