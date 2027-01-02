"""Scripted models that are also asked whether an answer reports a check nobody made."""

from __future__ import annotations

import json
from collections.abc import Callable
from functools import wraps
from typing import Any

from alysis_code.agent.check_claims import INSTRUCTIONS
from alysis_code.llm.openai_compat import LLMResponse


def reads_answers(unmade_claim: Callable[[dict[str, Any]], str] = lambda _evidence: ""):
    """Let a scripted client class answer that question outside its script.

    ``unmade_claim`` gets the steps and the answer, and returns the sentence that reports a
    check nobody made, or nothing."""

    def decorate(client_class):
        scripted = client_class.chat

        @wraps(scripted)
        def chat(self, **kwargs):
            messages = kwargs.get("messages") or [{}]
            if messages[0].get("content") != INSTRUCTIONS:
                return scripted(self, **kwargs)
            claim = unmade_claim(json.loads(messages[1]["content"]))
            reading = json.dumps({"unmade_check": bool(claim), "claim": claim})
            return LLMResponse(content=reading, tool_calls=[], raw={})

        client_class.chat = chat
        return client_class

    return decorate
