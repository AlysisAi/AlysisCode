"""Make a plugin tool's input schema one that every model API accepts.

A model API checks all tools of a request together. One schema it refuses fails the request,
and so every turn of the chat, whichever tool the turn needs. Model APIs refuse a root that
is a composition (`anyOf`, `oneOf`, `allOf`, `not`, `$ref`) or has no `properties`, and an
array without `items`. The rewrite says the same or less than the server's schema, never more:
the server still checks each call against its own.
"""

from __future__ import annotations

import copy
from typing import Any

from ..context.tool_schema_budgeter import JSON_SCHEMA_NAMED_SCHEMA_MAP_KEYS

_ROOT_COMPOSITION_KEYS = ("$ref", "allOf", "anyOf", "oneOf", "not", "enum", "const")
_VALUE_KEYS = frozenset({"enum", "const", "default", "example", "examples"})


def portable_tool_schema(schema: dict[str, Any]) -> dict[str, Any]:
    properties, required = _object_members(schema, document=schema, followed=set())
    portable = {key: item for key, item in schema.items() if key not in _ROOT_COMPOSITION_KEYS}
    portable["properties"] = properties
    portable.pop("required", None)
    if required or schema.get("required") is not None:
        portable["required"] = required
    return _with_array_items(portable)


def arguments_without_default(schema: dict[str, Any]) -> tuple[str, ...]:
    """The arguments a call can't go without: required, described, and with no default.

    Some generators also list as required what the server fills in with its default.
    """
    properties, required = _object_members(schema, document=schema, followed=set())
    return tuple(
        name
        for name in required
        if isinstance(properties.get(name), dict)
        and not _has_default(properties[name], document=schema, followed=set())
    )


def _has_default(schema: Any, *, document: dict[str, Any], followed: set[str]) -> bool:
    """Whether a value has a default, written on it or on a definition it refers to.

    ``followed`` holds the references already read, so one that leads back to itself ends.
    """
    if not isinstance(schema, dict):
        return False
    if "default" in schema:
        return True
    parts = [item for key in ("allOf", "anyOf", "oneOf") for item in _listed(schema.get(key))]
    reference = schema.get("$ref")
    if isinstance(reference, str) and reference not in followed:
        followed.add(reference)
        parts.append(_local_reference(reference, document))
    return any(_has_default(item, document=document, followed=followed) for item in parts)


def _object_members(
    schema: dict[str, Any], *, document: dict[str, Any], followed: set[str]
) -> tuple[dict[str, Any], list[str]]:
    """The properties an object schema names through its compositions, and those always required.

    ``followed`` holds the references already read, so one that leads back to itself ends.
    """
    own = schema.get("properties")
    properties = copy.deepcopy(own) if isinstance(own, dict) else {}
    own_required = schema.get("required")
    required = [name for name in _listed(own_required) if isinstance(name, str)]

    def members(value: Any) -> list[tuple[dict[str, Any], list[str]]]:
        return [
            _object_members(item, document=document, followed=followed)
            for item in _listed(value)
            if isinstance(item, dict)
        ]

    reference = schema.get("$ref")
    referenced = None
    if isinstance(reference, str) and reference not in followed:
        followed.add(reference)
        referenced = _local_reference(reference, document)
    for found, needed in members([referenced]) + members(schema.get("allOf")):
        for name, item in found.items():
            properties.setdefault(name, item)
        required += [name for name in needed if name not in required]
    for key in ("anyOf", "oneOf"):
        alternatives = members(schema.get(key))
        if not alternatives:
            continue
        choices: dict[str, list[Any]] = {}
        for found, _needed in alternatives:
            for name, item in found.items():
                if name not in properties and item not in choices.setdefault(name, []):
                    choices[name].append(item)
        for name, items in choices.items():
            properties[name] = items[0] if len(items) == 1 else {"anyOf": items}
        required += [
            name
            for name in alternatives[0][1]
            if name not in required and all(name in needed for _found, needed in alternatives)
        ]
    return properties, required


def _listed(value: Any) -> list[Any]:
    """A keyword's list; a server that wrote something else there said nothing usable."""
    return value if isinstance(value, list) else []


def _local_reference(reference: str, document: dict[str, Any]) -> Any:
    if not reference.startswith("#/"):
        return None
    node: Any = document
    for part in reference[2:].split("/"):
        node = (
            node.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(node, dict) else None
        )
    return node


def _with_array_items(value: Any, *, names: bool = False) -> Any:
    """``names``: the keys of ``value`` are property or definition names, not keywords."""
    if isinstance(value, list):
        return [_with_array_items(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {
        key: item
        if not names and key in _VALUE_KEYS
        else _with_array_items(item, names=not names and key in JSON_SCHEMA_NAMED_SCHEMA_MAP_KEYS)
        for key, item in value.items()
    }
    declared = result.get("type")
    if not names and (declared == "array" or isinstance(declared, list) and "array" in declared):
        result.setdefault("items", {})
    return result
