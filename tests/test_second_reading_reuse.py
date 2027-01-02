"""Second reading: an approval holds for the step the person saw, and for no other."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from alysis_code.acp.owl_permission_rules import read_rules
from alysis_code.ide.approval_binding import _tool_identity
from alysis_code.person_request import called_through


@pytest.mark.parametrize("spelled", ["send_mail ", " send_mail", "send_mail\n", "send_mail\u00a0"])
def test_a_step_run_through_another_tool_has_one_name_for_the_card_and_for_the_persons_rule(
    spelled: str,
) -> None:
    # The owl names the step it runs through the call-through tool, so it also chooses the spelling.
    through = called_through("agents", "use_tool", {"name": spelled, "arguments": {}})
    metadata = {
        "mcp_server_id": "agents",
        "mcp_tool_id": "use_tool",
        "mcp_call_through": True,
        "mcp_called_tool": through,
    }
    # The card, and a choice the person keeps, name the step without the space around it ...
    assert _tool_identity(metadata)["mcp_called_tool"] == "send_mail"
    # ... so the person's rule to be asked about that step holds for the same spelling.
    request = SimpleNamespace(kind="mcp", metadata=metadata, preview="")
    rules = read_rules({"askActions": [{"server": "agents", "tool": "send_mail"}]})
    assert rules.asks_first(request)


def test_the_call_through_tool_itself_and_an_empty_name_still_name_no_step() -> None:
    assert called_through("agents", "use_tool", {"name": "use_tool "}) is None
    assert called_through("agents", "use_tool", {"name": "  "}) is None
    assert called_through("agents", "use_tool", {"name": "send_mail"}) == "send_mail"
    assert called_through("notes", "use_tool", {"name": "send_mail"}) is None
