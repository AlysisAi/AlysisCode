"""Tool call ids a provider accepts when it reads history another model wrote.

A saved conversation keeps each call under the id its own provider chose. The next provider can
refuse that id for its length or its characters, and because the call stays in the history,
every later request of the chat then fails the same way. Ids a provider accepts are sent
unchanged; any other id becomes a digest of itself, so it is the same in every request.

- Anthropic Messages: ``^[a-zA-Z0-9_-]+$``, and no id twice in one request.
- Mistral: exactly nine letters and digits.
- OpenAI Chat Completions: at most 40 characters. Another server's own ids can be longer, and some
  keep data in them that they need back, so those are sent unchanged.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

_ALPHANUMERIC = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


@dataclass(frozen=True)
class ToolCallIdRule:
    accepted: re.Pattern[str]
    length: int
    prefix: str = ""
    unique: bool = False

    def digest(self, value: str) -> str:
        number = int.from_bytes(hashlib.sha256(value.encode("utf-8", "surrogatepass")).digest())
        chars = []
        for _ in range(self.length - len(self.prefix)):
            number, index = divmod(number, len(_ALPHANUMERIC))
            chars.append(_ALPHANUMERIC[index])
        return self.prefix + "".join(chars)


ANTHROPIC_TOOL_CALL_IDS = ToolCallIdRule(re.compile(r"[a-zA-Z0-9_-]+"), 37, "toolu_", unique=True)
MISTRAL_TOOL_CALL_IDS = ToolCallIdRule(re.compile(r"[a-zA-Z0-9]{9}"), 9)
OPENAI_TOOL_CALL_IDS = ToolCallIdRule(re.compile(r".{1,40}", re.DOTALL), 37, "call_")


class RequestToolCallIds:
    """The ids of one request. A result takes the id sent for the latest call it answers."""

    def __init__(self, rule: ToolCallIdRule) -> None:
        self._rule = rule
        self._sent: dict[str, str] = {}
        self._used: set[str] = set()

    def call(self, raw: str, *, native: bool = False) -> str:
        """The id to send for a call. ``native`` keeps the id of a block replayed verbatim."""
        sent = raw if native else self._accepted(raw)
        repeat = 1
        while self._rule.unique and not native and sent in self._used:
            repeat += 1
            sent = self._rule.digest(f"{raw}\n{repeat}")
        self._used.add(sent)
        self._sent[raw] = sent
        return sent

    def result(self, raw: str) -> str:
        return self._sent.get(raw) or self._accepted(raw)

    def _accepted(self, raw: str) -> str:
        return raw if self._rule.accepted.fullmatch(raw) else self._rule.digest(raw)
