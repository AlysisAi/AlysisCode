"""Which steps on its own computer an owl has not seen the effect of yet.

An input there, or a program that only started, says that it went out, not what it did. The owl sees
that when it looks at the screen, or when a step's own result shows it. The turn's stream
(acp/owl_turn.py) and the check of its answer (agent/owl_outcome_check.py) both go by this."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .person_request import OWN_COMPUTER_COMMAND


class UnseenSteps:
    def __init__(self) -> None:
        # Steps that typed, clicked or moved about on the owl's own computer.
        self._inputs: list[str] = []
        # Programs it started there.
        self._programs: list[str] = []

    @property
    def ids(self) -> tuple[str, ...]:
        return (*self._inputs, *self._programs)

    def follow(self, step_id: str, receipt: Mapping[str, Any]) -> tuple[str, ...]:
        """One step's receipt, in the order the steps ended. Gives the earlier steps it shows."""
        kind = receipt.get("kind")
        if kind == "ownComputerInput":
            if receipt.get("looked") is True:
                # Its own result shows the screen or page it left.
                return self.seen()
            self._inputs.append(step_id)
        elif kind == OWN_COMPUTER_COMMAND:
            if receipt.get("started") is not True:
                return self._settle(self._programs)
            self._programs.append(step_id)
        elif kind == "read":
            if receipt.get("ownComputer") is True and receipt.get("screen") is True:
                # Its clipboard, files or list of pages don't show what an input did.
                return self.seen()
            if receipt.get("tells") is True:
                return self._settle(self._programs)
        return ()

    def seen(self) -> tuple[str, ...]:
        """Nothing is left to look at: the steps that were."""
        return self._settle(self._inputs, self._programs)

    @staticmethod
    def _settle(*waiting: list[str]) -> tuple[str, ...]:
        settled = tuple(step_id for steps in waiting for step_id in steps)
        for steps in waiting:
            steps.clear()
        return settled
