from __future__ import annotations

import typer

computer_app = typer.Typer(add_completion=False, help="Owls' own private computers on this device.")


@computer_app.command()
def serve() -> None:
    """Run the computer host for the owl host that started it, bootstrapped over stdin."""
    from ...owl_computer.service import main

    main()


@computer_app.command()
def mcp(
    leave_out: list[str] = typer.Option(
        [], "--leave-out", help="A computer tool not to offer (repeat for more)."
    ),
    text_only: bool = typer.Option(
        False, "--text-only", help="The model takes no images, unless a call says otherwise."
    ),
) -> None:
    """Serve one owl's computer tools over MCP on stdio (ALYSIS_COMPUTER_URL and _TOKEN)."""
    from ...owl_computer.mcp_server import main

    main(leave_out=leave_out, text_only=text_only)
