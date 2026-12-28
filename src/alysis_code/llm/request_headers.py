"""Check that request headers can be sent at all, before a request is made."""

from __future__ import annotations

import re
from collections.abc import Mapping

from .provider_limits import mark_provider_call_non_retryable
from .types import LLMError

# HTTP allows no line break or other control character except a tab inside a header value, and
# the HTTP client encodes text headers as ASCII.
_UNSENDABLE = re.compile(r"[^\t\x20-\x7e]")
_DEFAULT_ACCEPT_ENCODING = "identity"
_CREDENTIAL_HEADERS = frozenset({"authorization", "x-api-key", "x-goog-api-key"})


def sendable_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """The headers without white space around the values, or an error that says what to change.

    A key pasted with a line break in it fails inside the HTTP client. That error looks like a
    network failure, so it was repeated until the retries ran out, and its text quotes the key.
    The value is never part of the message here.
    """
    checked: dict[str, str] = {}
    for name, value in headers.items():
        text = value.strip()
        scheme, separator, credential = text.partition(" ")
        if name.casefold() == "authorization" and separator:
            text = f"{scheme} {credential.strip()}"
        if _UNSENDABLE.search(text):
            is_credential = name.casefold() in _CREDENTIAL_HEADERS
            what = "The saved API key" if is_credential else f"The request header {name!r}"
            error = LLMError(
                f"{what} has a line break or another character in it that cannot be sent. "
                "Copy it again and save it in one piece. Nothing was sent to the provider."
            )
            if is_credential:
                error.provider_error_code = "invalid_api_key"  # type: ignore[attr-defined]
            mark_provider_call_non_retryable(error)
            raise error
        checked[name] = text
    return checked


def request_headers_to_send(headers: dict[str, str]) -> dict[str, str]:
    request_headers = sendable_headers(headers)
    if not any(key.lower() == "accept-encoding" for key in request_headers):
        request_headers["accept-encoding"] = _DEFAULT_ACCEPT_ENCODING
    return request_headers
