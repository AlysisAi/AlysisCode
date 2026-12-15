"""Reviewed connector operation descriptors. Parsing does not establish provenance."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class OwlDelivery:
    channel: str
    kind: str
    reviewable: bool
    body_field: str | None = None
    target_fields: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class OwlOperation:
    revision: str
    risk: str | None = None
    delivery: OwlDelivery | None = None


def _delivery(raw: object) -> OwlDelivery | None:
    if not isinstance(raw, dict):
        return None
    channel, kind, reviewable = raw.get("channel"), raw.get("kind"), raw.get("reviewable")
    if (
        channel not in ("message", "email")
        or kind not in (channel, "reply")
        or not isinstance(reviewable, bool)
    ):
        return None
    keys = {"channel", "kind", "reviewable"}
    if not reviewable and raw.keys() == keys:
        return OwlDelivery(channel, kind, False)
    if raw.keys() != keys | {"bodyField", "targetFields"}:
        return None
    body, targets = raw["bodyField"], raw["targetFields"]
    if not isinstance(targets, list) or not 1 <= len(targets) <= 8:
        return None
    seen: set[str] = set()
    for key in (body, *targets):
        if (
            not isinstance(key, str)
            or not 1 <= len(key) <= 128
            or key.startswith("-")
            or not key.replace("-", "_").isidentifier()
        ):
            return None
        canonical = unicodedata.normalize("NFKC", key).casefold()
        if canonical in seen or canonical in ("__proto__", "constructor", "prototype"):
            return None
        seen.add(canonical)
    return OwlDelivery(channel, kind, reviewable, body, tuple(targets))


def parse_owl_operation(raw: object) -> OwlOperation | None:
    """Parse only the versioned shape. The caller must verify the binding and revision."""
    if not isinstance(raw, dict) or raw.keys() - {"v", "revision", "risk", "delivery"}:
        return None
    version, revision, risk = raw.get("v"), raw.get("revision"), raw.get("risk")
    if (
        type(version) is not int
        or version != 1
        or not isinstance(revision, str)
        or not re.fullmatch(r"[a-f0-9]{64}", revision)
        or (
            "risk" in raw
            and risk not in ("destructive", "security", "public", "purchase", "warning")
        )
    ):
        return None
    delivery = None
    if "delivery" in raw:
        delivery = _delivery(raw["delivery"])
        if delivery is None:
            return None
    return OwlOperation(revision, risk, delivery)
