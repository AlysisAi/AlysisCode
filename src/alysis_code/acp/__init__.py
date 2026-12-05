"""Agent Client Protocol (ACP) mode: ``alysis acp``.

ACP hosts (editors, and agent harnesses such as Alysis Owls) start the engine as an ACP agent
over stdio. The engine runs its own IDE bridge in the same process and translates between the
two protocols, so sessions, approvals, tools and cancellation have one implementation. See
``docs/acp.md``.
"""

from __future__ import annotations
