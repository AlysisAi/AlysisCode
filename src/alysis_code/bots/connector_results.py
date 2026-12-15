"""The desktop plugin's bounded reply, and the independent text and visual evidence for an Owl."""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import ConfigDict, Field, JsonValue, StrictBool, field_validator

from .models import Input

if TYPE_CHECKING:
    from ..hub_apps import HubCallResult

CONNECTOR_RESULT_CAPABILITY = "owl_connector_results_v1"
CONNECTOR_REPLY_BYTES = 4 * 1024 * 1024
CONNECTOR_TEXT_BYTES = 256 * 1024
CONNECTOR_STRUCTURED_BYTES = 64 * 1024
CONNECTOR_IMAGE_BYTES = 1024 * 1024
CONNECTOR_IMAGE_PIXELS = 16_000_000
Count = Annotated[int, Field(strict=True, ge=0, le=2**53 - 1)]
_INLINE_IMAGE = re.compile(
    r"(?i:data:image/[a-z0-9.+-]+;base64,)[A-Za-z0-9+/=_-]*"
    r"|(?:iVBORw0KGgo|/9j/)[A-Za-z0-9+/=]{24,}"
)
_INLINE_HUB_MEDIA = re.compile(
    r"(?i:data:(?:image|audio|video)/[a-z0-9.+-]+(?:;[a-z0-9-]+=[a-z0-9._+-]+)*;base64,)[A-Za-z0-9+/_=-]*"
    r'|(?<![^\s"])(?:iVBORw0KGgo|/9j/|R0lGOD[dl]h)[A-Za-z0-9+/=]{24,}'
)
_TYPED_MEDIA = re.compile(r'"(?:type|mimeType|mime_type)"\s*:\s*"(?i:image|audio|video)(?:/|")')


class ConnectorOmissions(Input):
    text_bytes: Count = 0
    images: Count = 0
    blocks: Count = 0
    structured: StrictBool = False


class ConnectorImage(Input):
    model_config = ConfigDict(str_strip_whitespace=False)
    mime_type: Literal["image/png", "image/jpeg"]
    data: str = Field(max_length=((CONNECTOR_IMAGE_BYTES + 2) // 3) * 4, repr=False)


class ConnectorEvidence(Input):
    model_config = ConfigDict(str_strip_whitespace=False)
    version: int = Field(strict=True, ge=1, le=1)
    text: str = Field(max_length=CONNECTOR_TEXT_BYTES, repr=False)
    structured_content: dict[str, JsonValue] | None = Field(default=None, repr=False)
    image: ConnectorImage | None = Field(default=None, repr=False)
    omitted: ConnectorOmissions | None = None

    @field_validator("text")
    @classmethod
    def bounded_text(cls, value):
        if len(value.encode("utf-8")) > CONNECTOR_TEXT_BYTES:
            raise ValueError("Connector text exceeds its UTF-8 byte limit.")
        return value

    @field_validator("structured_content")
    @classmethod
    def bounded_structure(cls, value):
        if value is not None:
            raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            if len(raw.encode("utf-8")) > CONNECTOR_STRUCTURED_BYTES:
                raise ValueError("Structured connector content exceeds its UTF-8 byte limit.")
        return value


@dataclass(frozen=True)
class ConnectorResult:
    receipt: dict[str, Any] = field(repr=False)
    image_url: str | None = field(default=None, repr=False)
    width: int = 0
    height: int = 0


def _connector_envelope(value):
    return (
        isinstance(value, dict)
        and value.get("content_is_untrusted") is True
        and isinstance(value.get("plugin"), str)
        and isinstance(value.get("tool"), str)
        and isinstance(value.get("is_error"), bool)
        and (
            isinstance(value.get("result"), str) or value.get("retention") in ("saved", "not_saved")
        )
    )


def connector_source_status(name, value):
    """Bounded source flags from the service's connector envelope, never the app's nested data."""
    if not isinstance(name, str) or not name.startswith("mcp__") or not _connector_envelope(value):
        return {}
    flags = {}
    if value["is_error"]:
        flags["is_error"] = True
    if value.get("completeness") in ("partial", "unknown"):
        flags["completeness"] = value["completeness"]
    if value.get("omitted"):
        flags["omitted_content"] = True
    if value.get("retention") == "not_saved":
        flags["retention"] = "not_saved"
    return {"source_receipt": flags} if flags else {}


def archived_connector_evidence(name, content):
    """Apply current media handling when paging an archive written by an older Owl service."""
    if not isinstance(name, str) or not name.startswith("mcp__"):
        return content, {}
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        return content, {}
    if not _connector_envelope(value):
        return content, {}
    if name.startswith("mcp__hub_") and isinstance(value.get("result"), str):
        text, removed = _hub_receipt_text(value["result"], value.get("completeness") == "partial")
        if removed and text != value["result"]:
            value["result"] = text
            previous = value.get("omitted")
            value["omitted"] = {**(previous if isinstance(previous, dict) else {}), "media": True}
            content = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return content, connector_source_status(name, value)


def _text_without_images(text: str, image_data: str) -> tuple[str, int]:
    text, removed = _INLINE_IMAGE.subn("[inline image omitted]", text)
    if len(image_data) >= 32 and image_data in text:
        removed += text.count(image_data)
        text = text.replace(image_data, "[inline image omitted]")
    return text, removed


def _structured_without_media(value, image_data):
    """Keep numeric fields, links and other usable evidence beside repeated media."""
    if isinstance(value, str):
        return _text_without_images(value, image_data)
    if isinstance(value, list):
        parts = [_structured_without_media(item, image_data) for item in value]
        return [item for item, _ in parts], any(removed for _, removed in parts)
    if isinstance(value, dict):
        mime = value.get("mimeType") or value.get("mime_type")
        media = value.get("type") in ("image", "audio", "video") or (
            isinstance(mime, str) and mime.lower().startswith(("image/", "audio/", "video/"))
        )
        fields, omitted = {}, False
        for key, child in value.items():
            if _text_without_images(key, image_data)[1]:
                omitted = True
                continue
            if media and key in ("data", "blob") and isinstance(child, str):
                omitted = True
                continue
            fields[key], changed = _structured_without_media(child, image_data)
            omitted = omitted or changed
        return fields, omitted
    return value, False


_HUB_JSON_TOKEN = re.compile(
    r'(?P<string>"(?:[^"\\]++|\\(?:.|\Z))*+(?P<closed>"|\Z))(?P<key>\s*:)?|[{}]'
)
_HUB_MEDIA_PLACEHOLDER = "[inline media omitted]"


@dataclass
class _JsonObjectMedia:
    declared: bool = False
    fields: list[tuple[int, int]] = field(default_factory=list)


def _hub_source_text(source):
    """Redact declared media in place. Other JSON lexemes, including exact decimals, stay intact."""
    spans = []
    if _TYPED_MEDIA.search(source):
        frames = []
        pending, after = "", 0
        for token in _HUB_JSON_TOKEN.finditer(source):
            if token[0] == "{":
                frames.append(_JsonObjectMedia())
            elif token[0] == "}":
                if frames:
                    obj = frames.pop()
                    if obj.declared:
                        spans.extend(obj.fields)
            elif token["key"]:
                pending, after = token["string"][1:-1], token.end()
                continue
            elif frames and pending and not source[after : token.start()].strip():
                value, obj = token["string"], frames[-1]
                if pending in ("data", "blob"):
                    obj.fields.append((token.start() + 1, token.end() - len(token["closed"])))
                elif pending == "type" and value in ('"image"', '"audio"', '"video"'):
                    obj.declared = True
                elif pending in ("mimeType", "mime_type") and value.lower().startswith(
                    ('"image/', '"audio/', '"video/')
                ):
                    obj.declared = True
            pending = ""
        # A legacy broker may have cut the source mid-object or mid-string.
        for obj in frames:
            if obj.declared:
                spans.extend(obj.fields)
    cut_inside = any(end == len(source) for _, end in spans)
    if spans:
        start, parts = 0, []
        for left, right in sorted(spans):
            parts.extend((source[start:left], _HUB_MEDIA_PLACEHOLDER))
            start = right
        parts.append(source[start:])
        source = "".join(parts)
    last_inline_end = -1

    def omit(match):
        nonlocal last_inline_end
        last_inline_end = match.end()
        return _HUB_MEDIA_PLACEHOLDER

    clean, inline = _INLINE_HUB_MEDIA.subn(omit, source)
    return clean, bool(spans or inline), cut_inside or last_inline_end == len(source)


def _hub_receipt_text(text, partial):
    """Inspect both actual source excerpts when an older broker bounded its reply."""
    if partial and '"start_excerpt"' in text:
        try:
            bounded = json.loads(text)
        except (ValueError, RecursionError):
            bounded = None
        if isinstance(bounded, dict) and bounded.get("partial_result") is True:
            start, end = bounded.get("start_excerpt"), bounded.get("end_excerpt")
            if isinstance(start, str) and isinstance(end, str):
                bounded["start_excerpt"], first, cut_media = _hub_source_text(start)
                # We may have the tail of a JSON object without its opening delimiter.
                # A synthetic delimiter lets the scanner locate its complete, visible fields.
                prefix = "{" if end.lstrip().startswith((",", '"')) else ""
                if cut_media:
                    # Only the leading, unattributed fragment can continue the binary string.
                    # A number or a complete JSON field in this excerpt remains evidence.
                    end, clipped = re.subn(
                        r'^(?![0-9]+")[A-Za-z0-9+/=]{24,}(?=")',
                        "[unattributed fragment omitted]",
                        end,
                        count=1,
                    )
                    if clipped:
                        prefix = '{"_cut":"'
                cleaned, last, _ = _hub_source_text(prefix + end)
                bounded["end_excerpt"] = cleaned[len(prefix) :]
                if first or last:
                    clean = json.dumps(bounded, separators=(",", ":"), ensure_ascii=False)
                    # A previously sliced UTF-16 string can end on a lone surrogate.
                    return clean.encode("utf-8", "backslashreplace").decode("utf-8"), True
                return text, False
    clean, removed, _ = _hub_source_text(text)
    return clean, removed


def owl_hub_result(catalog: dict, tool: str, reply: HubCallResult, *, read_only: bool) -> dict:
    """Deliver broker text in an Owl turn without re-encoding it as a GitHub MCP reply.

    The broker bounds JSON in UTF-16 units. Its entire text can exceed the desktop
    MCP byte limit even before wrapping. Use the same evidence checks as Cloud
    receipts, including legacy cuts, then let the session archive page the result.
    """
    from ..agent.errors import AgentRuntimeError
    from ..mcp.untrusted_content import build_untrusted_mcp_text_block

    if not reply.sent:
        raise AgentRuntimeError(
            "The connector did not confirm the entire operation.",
            result_payload={
                "error_code": "hub_incomplete",
                "dispatch_state": "unknown" if reply.partial else "not_dispatched",
            },
        )
    receipt = connector_result(
        catalog["plugin_id"],
        catalog["name"],
        tool,
        {
            "text": reply.text,
            "is_error": reply.is_error,
            "partial": reply.partial,
            "omitted_media": reply.omitted_media,
        },
    )
    assert isinstance(receipt, dict)
    partial = receipt.get("completeness") == "partial"
    evidence = {
        "server_id": catalog["server_id"],
        "tool_name": tool,
        "is_error": reply.is_error,
        **{key: receipt[key] for key in ("completeness", "message", "omitted") if key in receipt},
        "text": build_untrusted_mcp_text_block(
            source_type="tool_result",
            server_id=catalog["server_id"],
            source_name=tool,
            text=receipt["result"],
            truncated=partial,
        ),
    }
    if partial and not read_only:
        # Preserve evidence without confirming or repeating a possible change.
        raise AgentRuntimeError(
            "The connector returned only part of its reply. Check the outcome without repeating the action.",
            result_payload={
                "error_code": "hub_incomplete",
                "dispatch_state": "unknown",
                **evidence,
                "is_error": True,
            },
        )
    return evidence


def connector_result(
    plugin_id: str, plugin: str, tool: str, result: dict
) -> dict | ConnectorResult:
    """Preserve useful text even when the visual is unavailable or omitted."""
    receipt = {
        "plugin": plugin,
        "tool": tool,
        "is_error": bool(result.get("is_error")),
        "result": result.get("text", ""),
        "content_is_untrusted": True,
    }
    evidence = result.get("evidence")
    if evidence is None:
        text = receipt["result"]
        at_limit = len(text.encode("utf-16-le", errors="surrogatepass")) >= 120000
        if plugin_id.startswith("hub."):
            # Older brokers sliced serialized JSON at 60,000 UTF-16 units without a marker.
            if result.get("partial") is True:
                receipt["completeness"] = "partial"
                receipt["message"] = (
                    "Only the beginning and end fit. Inspect this receipt first. Repeating the same "
                    "request cannot recover omitted rows. Use a narrower query or page if the tool "
                    "supports one; otherwise report the gap. Do not repeat a change."
                )
            elif at_limit:
                try:
                    json.loads(text)
                except (ValueError, RecursionError):
                    if text and 0xD800 <= ord(text[-1]) <= 0xDBFF:
                        receipt["result"] = text[:-1]
                    receipt["completeness"] = "partial"
                    receipt["message"] = (
                        "The app reached its legacy result limit. Inspect this receipt first. "
                        "To recover missing details, use a narrower or paginated read if available. "
                        "Otherwise report the gap. Do not repeat a change."
                    )
            receipt["result"], removed = _hub_receipt_text(
                receipt["result"], result.get("partial") is True
            )
            if removed or result.get("omitted_media") is True:
                receipt["omitted"] = {"media": True}
                receipt["message"] = (
                    receipt.get("message", "")
                    + " Embedded media was omitted. Use the retained text and metadata. Do not repeat a change to recover media."
                ).strip()
        else:
            # Old desktops drop nontext blocks and slice at 60,000 JavaScript UTF-16 units.
            receipt["result"] = _text_without_images(text, "")[0]
            receipt["completeness"] = "unknown"
            if not text.strip():
                receipt["message"] = (
                    "The legacy desktop returned no readable evidence. It may have omitted media."
                )
            elif at_limit:
                receipt["message"] = (
                    "The legacy desktop reached its text limit. More content may have been cut off."
                )
            else:
                receipt["message"] = (
                    "The legacy desktop returned text only. Whether it omitted other content is unknown."
                )
            receipt["message"] += " Do not repeat the action to recover a result."
        return receipt

    receipt["result_version"] = 1
    omitted = {k: v for k, v in (evidence.get("omitted") or {}).items() if v}
    image = evidence.get("image")
    encoded_image = (image or {}).get("data", "")
    text = evidence["text"]
    # Some connectors echo their image in text or structuredContent. Only the validated
    # visual may carry pixels; the model's text and task archive keep a small omission.
    text, removed = _text_without_images(text, encoded_image)
    receipt["result"] = text
    if removed:
        omitted["blocks"] = omitted.get("blocks", 0) + removed
    structured = evidence.get("structured_content")
    if structured is not None:
        receipt["structured_content"], changed = _structured_without_media(
            structured, encoded_image
        )
        if changed:
            omitted["structured"] = True
    if omitted:
        receipt["omitted"] = omitted
        receipt["message"] = (
            "Some connector content was omitted. Use the retained evidence and disclose any relevant gap; do not repeat the action to recover it."
        )
    if image is None:
        if not text.strip() and structured is None and not omitted:
            receipt["message"] = (
                "The connector returned no content to inspect. Do not infer an outcome from empty output."
            )
        return ConnectorResult(receipt)

    # Use the Library's content sniffing, bounded decoding, orientation, downsampling and
    # metadata stripping. Never send the desktop's unverified bytes or follow a URL.
    from .documents import DocumentError, image_size, picture, sniff

    try:
        raw = base64.b64decode(encoded_image, validate=True)
        if (
            not raw
            or len(raw) > CONNECTOR_IMAGE_BYTES
            or image["mime_type"] != f"image/{sniff(raw[:16])}"
        ):
            raise ValueError
        width, height = image_size(raw)
        if width * height > CONNECTOR_IMAGE_PIXELS:
            raise ValueError
        decoded = picture(raw)
    except (ValueError, binascii.Error, DocumentError):
        receipt["visual_error"] = "invalid_or_unsupported_image"
        receipt["message"] = (
            "The returned image could not be shown. Use the retained evidence; do not invent visual details or repeat the action."
        )
        return ConnectorResult(receipt)
    if decoded.frames > 1:
        receipt["visual_frames"] = decoded.frames
        receipt["message"] = (
            "Only the first frame of the returned image is available. Other frames were omitted."
        )
    return ConnectorResult(receipt, decoded.data_url, decoded.width, decoded.height)
