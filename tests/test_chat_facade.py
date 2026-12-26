"""The chat modules a test leaves behind are the ones it started with (see _chat_facade.py)."""

import pytest
from _chat_facade import chat_module_globals, restored_chat_modules

from alysis_code import cli as cli_mod
from alysis_code.cli_impl import chat as chat_facade
from alysis_code.cli_impl.chat import loop as chat_loop


def test_functions_replaced_during_a_chat_do_not_reach_the_next_test():
    def keeps_the_tools(*, session, mode):
        pass

    def started_with():
        return [dict(module) for module in chat_module_globals()]

    before = started_with()
    with restored_chat_modules():
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(cli_mod, "_rebuild_session_tools_for_mode", keeps_the_tools)
            chat_facade._sync_cli_globals(cli_mod)
            chat_facade._commands_module()._sync_command_globals(vars(chat_facade))
        # Undoing the change on the CLI module leaves the chat's own copy in place.
        assert chat_loop._rebuild_session_tools_for_mode is keeps_the_tools
    assert started_with() == before
