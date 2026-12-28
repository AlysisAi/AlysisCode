from __future__ import annotations

import hashlib
import math
import re
import threading
from collections import OrderedDict
from collections.abc import Hashable
from functools import lru_cache

_TOKEN_ENCODING_NAME = "cl100k_base"
_TOKEN_LIKE_RE = re.compile(r"\w+|[^\w\s]", re.UNICODE)
_WORD_RE = re.compile(r"\w+", re.UNICODE)


@lru_cache(maxsize=1)
def _token_encoder() -> object | None:
    try:
        import tiktoken  # type: ignore[import-not-found]

        return tiktoken.get_encoding(_TOKEN_ENCODING_NAME)
    except Exception:
        return None


_warming = threading.Event()

# Context reporting, budgeting and compaction count the same serialized tool
# definitions and messages many times. Keep only a digest and its exact count.
# The offline estimate during warmup must never replace a real encoder count.
_COUNT_CACHE_SIZE = 512
_counts: OrderedDict[tuple[object, bytes], int] = OrderedDict()
_counts_lock = threading.Lock()


# The vocabulary is read from disk in well under a second. The first time it is
# downloaded, and that request has no time limit of its own: a network that takes
# the connection and never answers must not hold up the person's message.
_ENCODER_WAIT_SECONDS = 5.0


def warm_token_encoder() -> threading.Thread | None:
    """Use the offline estimate while the first vocabulary loads."""
    if _warming.is_set() or _token_encoder.cache_info().currsize:
        return None

    def load() -> None:
        try:
            _token_encoder()
        finally:
            _warming.clear()

    _warming.set()
    thread = threading.Thread(target=load, name="alysis-token-encoder", daemon=True)
    thread.start()
    return thread


def _ready_token_encoder() -> object | None:
    """The encoder, or None while its vocabulary is still on the way."""
    if hasattr(_token_encoder, "cache_info"):
        loading = warm_token_encoder()
        if loading is not None:
            loading.join(_ENCODER_WAIT_SECONDS)
        if _warming.is_set():
            return None
    return _token_encoder()


def _fallback_estimate_tokens(text: str) -> int:
    pieces = _TOKEN_LIKE_RE.findall(text)
    if not pieces:
        return 1 if text else 0

    total = 0
    for piece in pieces:
        if _WORD_RE.fullmatch(piece):
            total += max(1, math.ceil(len(piece.encode("utf-8", errors="surrogatepass")) / 4))
        else:
            total += 1
    return total


def estimate_tokens(text: str) -> int:
    if not text:
        return 0

    encoder = None if _warming.is_set() else _ready_token_encoder()
    if encoder is not None:
        key = None
        if len(text) >= 256 and isinstance(encoder, Hashable):
            digest = hashlib.sha256(text.encode("utf-8", errors="surrogatepass")).digest()
            key = encoder, digest
            with _counts_lock:
                cached = _counts.get(key)
                if cached is not None:
                    _counts.move_to_end(key)
                    return cached
        try:
            try:
                count = len(encoder.encode(text))  # type: ignore[attr-defined]
            except ValueError:
                # The text names a control token of the vocabulary; here it is only text.
                count = len(encoder.encode(text, disallowed_special=()))  # type: ignore[attr-defined]
        except Exception:
            return _fallback_estimate_tokens(text)
        if key is not None:
            with _counts_lock:
                _counts[key] = count
                if len(_counts) > _COUNT_CACHE_SIZE:
                    _counts.popitem(last=False)
        return count

    return _fallback_estimate_tokens(text)


_TRIM_MARKER = "\n\n...[TRUNCATED FOR TOKEN BUDGET]...\n\n"


def trim_text_to_budget(
    text: str, max_tokens: int, *, marker: str = _TRIM_MARKER
) -> tuple[str, bool]:
    if max_tokens <= 0:
        return "", bool(text)

    current = estimate_tokens(text)
    if current <= max_tokens:
        return text, False

    marker_tokens = max(1, estimate_tokens(marker))

    if max_tokens <= marker_tokens + 2:
        return marker, True

    avg_chars_per_token = max(1, len(text) // max(1, current))
    available = max_tokens - marker_tokens
    head_tokens = available // 2
    tail_tokens = available - head_tokens
    head_chars = max(32, head_tokens * avg_chars_per_token)
    tail_chars = max(32, tail_tokens * avg_chars_per_token)

    def _build() -> str:
        if head_chars + tail_chars >= len(text):
            return text
        return text[:head_chars] + marker + text[-tail_chars:]

    candidate = _build()
    while estimate_tokens(candidate) > max_tokens and (head_chars > 32 or tail_chars > 32):
        head_chars = max(32, int(head_chars * 0.9))
        tail_chars = max(32, int(tail_chars * 0.9))
        candidate = _build()

    return candidate, True


def input_window(cap: object, *, headroom: int = 0, safety_margin: int = 0) -> int:
    """Apply input-only limits separately from the space shared with generation."""
    window = int(getattr(cap, "context_window_tokens", 8192)) - headroom
    provider = getattr(cap, "provider_max_input_tokens", None)
    if type(provider) is int and provider > 0:
        window = min(window, provider)
    # An input-only plan already has its own counting margin.
    window -= max(0, int(safety_margin))
    plan = getattr(cap, "max_input_tokens", None)
    if type(plan) is int and plan > 0:
        window = min(window, plan - getattr(cap, "input_counting_margin", 0))
    return max(1, window)


def compute_input_budget(
    cap: object, safety_margin: int = 512, *, requested_output_tokens: int | None = None
) -> int:
    """Budget history without promising the maximum possible response on every turn.

    Leave up to 5% of the shared window for generation. A smaller request or grant
    needs less room. The transport must fit actual generation to the remaining window.
    """
    context = int(getattr(cap, "context_window_tokens", 8192))
    output = int(
        getattr(cap, "effective_max_output_tokens", getattr(cap, "max_output_tokens", 2048))
    )
    if type(requested_output_tokens) is int and requested_output_tokens > 0:
        output = min(output, requested_output_tokens)
    headroom = min(max(0, output), (context + 19) // 20)
    return input_window(cap, headroom=headroom, safety_margin=safety_margin)
