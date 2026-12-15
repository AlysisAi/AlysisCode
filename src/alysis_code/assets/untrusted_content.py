from __future__ import annotations

import re

_ASSET_MARKER = re.compile(
    r"\[\s*(/?)\s*asset_untrusted_content\s*\]"
    r"|---\s*(begin|end)\s+untrusted\s+asset\s+content\s*---"
    r"|<\s*/?\s*asset_(?:summary|content)\b",
    re.I,
)


def build_untrusted_asset_text_block(
    *,
    asset_id: str,
    text: str,
    mime_type: str | None = None,
    original_char_count: int | None = None,
    truncated: bool = False,
) -> str:
    body = _neutralize_asset_text_body(text)
    char_count = original_char_count if original_char_count is not None else len(body)
    return "\n".join(
        [
            "[ASSET_UNTRUSTED_CONTENT]",
            f"asset_id: {_neutralize_asset_text_body(asset_id)}",
            f"mime_type: {_neutralize_asset_text_body(mime_type or 'unknown')}",
            f"char_count: {char_count}",
            f"truncated: {'true' if truncated else 'false'}",
            "--- BEGIN UNTRUSTED ASSET CONTENT ---",
            body,
            "--- END UNTRUSTED ASSET CONTENT ---",
            "[/ASSET_UNTRUSTED_CONTENT]",
        ]
    )


def _neutralize_asset_text_body(text: str) -> str:
    def literal(match: re.Match[str]) -> str:
        if match[2]:
            return f"--- {match[2].upper()} UNTRUSTED ASSET CONTENT (asset literal) ---"
        if match[1] is not None:
            return f"[{match[1]}ASSET_UNTRUSTED_CONTENT (asset literal)]"
        return match[0].replace("<", "&lt;")

    return _ASSET_MARKER.sub(literal, str(text))
