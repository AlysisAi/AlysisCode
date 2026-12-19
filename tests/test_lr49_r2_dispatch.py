"""Inert follow-up controls at shell syntax and real service dispatch boundaries."""

import pytest
import test_lr49_github_credential_gate as owner
from test_approval_review import _Surface

from alysis_code.agent.errors import ApprovalDeclinedError

harness = owner.harness


@pytest.mark.parametrize(
    "command",
    [
        "# '\ngit push origin main\n# '",
        "# '\ngit pu\\\nsh origin main\n# '",
        "sh -ce 'git push origin main'",
        "bash -ec 'git push origin main'",
        "env LABEL=x sh -ce 'git pu\\\nsh origin main'",
        "sh -c \"sh -ce 'git push origin main'\"",
        "bash -c 'exec -a fixture git push origin HEAD:main'",
        "bash -c 'exec -a fixture git pu\\\nsh origin main'",
        "env LABEL=x bash -c 'exec -a fixture gh pr create --title fixture'",
        "if true; then git push origin main; fi",
        "while true; do git push origin main; break; done",
    ],
)
@pytest.mark.parametrize("mode", ["auto", "fullaccess"])
def test_unsupported_shell_grammar_cannot_bypass_person(harness, command, mode):
    build, dispatched, _, _ = harness
    surface = _Surface(allow=False)
    with pytest.raises(ApprovalDeclinedError):
        build(surface, mode, True)["shell_run"].run({"cmd": command})
    assert not dispatched
    assert surface.requests[-1].metadata["always_ask_person"]
    assert surface.requests[-1].command == command


def test_wrapper_options_do_not_guess_argument_arity():
    from alysis_code.command_review_rules import github_write_reason

    # The real tool separately blocks sudo before reaching this gate.
    assert github_write_reason("sudo --chdir fixture git push origin main", dialect="posix")
