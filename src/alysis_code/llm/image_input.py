"""Whether a client's model is declared to read text only.

A provider refuses the whole request when a text-only model is sent an image, and the image stays
in the conversation, so every later request of that chat fails the same way. Requests to such a
model carry a short note in place of each image instead (``agent.llm_calls``).

Only a declared capability counts. A model the registry knows nothing about keeps receiving
images and its provider decides: a missing vision flag is not evidence that a model can't see.
"""

from __future__ import annotations

from typing import Any

from .output_limit import _GUESSED_SOURCE_SUFFIX

_UNDECLARED_SOURCES = frozenset({"", "fallback"})


def declared_text_only(model_meta: Any) -> bool:
    """Whether a metadata source declares that the model takes no image input."""
    if getattr(model_meta, "supports_vision", None) is not False:
        return False
    source = getattr(model_meta, "field_sources", {}).get("supports_vision")
    return (
        isinstance(source, str)
        and source not in _UNDECLARED_SOURCES
        and not source.endswith(_GUESSED_SOURCE_SUFFIX)
    )


def bind_image_input(client: Any, model_meta: Any) -> None:
    """Remember, with the client's current model, whether that model is declared text-only."""
    client._text_only_model = client.model if declared_text_only(model_meta) else None


def reads_text_only(client: Any) -> bool:
    """Whether the client's current model was declared text-only when the client was bound.

    A model changed in place without binding again is never treated as text-only, so a stale
    binding can't take images away from a model that reads them.
    """
    model = getattr(client, "_text_only_model", None)
    return isinstance(model, str) and model == getattr(client, "model", None)
