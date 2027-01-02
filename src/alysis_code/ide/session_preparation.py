"""What an engine that waits for its first chat can do before that chat comes.

The first session of a process loads about 200 modules and the token vocabulary, and its first
command on Windows checks the bundled tools. None of it depends on the chat, all of it is kept
for the life of the process, and on a slow computer it is most of the time until the first
answer. A host that starts an engine ahead of time asks for it with session.prepare.

Nothing here decides anything: what is missing or fails is done, and reported, where it is
needed, exactly as without preparation.
"""

from __future__ import annotations

import os
import platform
import threading
from contextlib import suppress
from importlib import import_module

# What creating a session and its first turn load beyond what these bring along
# (tests/test_session_preparation.py names a module that is missing here).
_MODULES = (
    "_build_info",
    "agent.session",
    "agent.turn.core",
    "agent.anytime_checkpoint",
    "agent.owl_pictures",
    "agent.task_artifact_binding",
    "agent.task_notes",
    "agent.tool_discovery",
    "cli_impl.chat.loop",
    "cli_impl.commands.chat_resume_helpers",
    "cli_impl.commands.welcome",
    "git_ignore_rules",
    "git_native",
    "git_shell_inspection",
    "memory_artifacts",
    "memory_pages",
    "memory_sources",
    "model_catalog",
    "saved_keys",
    "surface.theme",
    "tools.git",
    "tools.shell",
    "windows_mxc",
    # On Windows a session needs the first, and the check of the tools both. That check runs beside
    # the requests, where nothing should be loaded.
    "windows_mxc_bundle",
    "windows_toolchain",
)


def prepare_for_sessions() -> None:
    """Load what the first session needs. Runs on the thread that serves requests, so no request
    meets a half-loaded module; a session asked for meanwhile would have to load it itself."""
    for name in _MODULES:
        with suppress(Exception):
            import_module(f"alysis_code.{name}")
    with suppress(Exception):
        from ..token_budget import estimate_tokens

        estimate_tokens("ready")
    if os.name == "nt":
        # Not needed to open a session, so that never waits for it. Each check keeps its own
        # answer and looks again at every command whether it still holds.
        threading.Thread(
            target=_check_command_tools, name="alysis-command-tools", daemon=True
        ).start()


def _check_command_tools() -> None:
    from ..config import load_config
    from ..sandbox_runner import select_shell_sandbox_backend
    from ..sandbox_settings import resolve_shell_sandbox_settings
    from ..windows_mxc import prepare_command_tools

    with suppress(Exception):
        settings = resolve_shell_sandbox_settings(load_config())
        if select_shell_sandbox_backend(settings, system=platform.system().lower()).backend == (
            "windows-mxc"
        ):
            prepare_command_tools()
