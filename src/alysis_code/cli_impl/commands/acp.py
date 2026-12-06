from __future__ import annotations

import typer


def acp() -> None:
    """Run Alysis Code as an Agent Client Protocol (ACP) agent over stdio.

    For ACP hosts (editors and agent harnesses): they start this command and talk to it on
    stdin and stdout. It uses this computer's Alysis sign-in and settings.
    """
    # Registering the CLI must not construct the engine's execution dependency graph.
    from ...acp.agent import run_acp_server

    raise typer.Exit(code=run_acp_server())
