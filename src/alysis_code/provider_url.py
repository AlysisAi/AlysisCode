from __future__ import annotations

from ipaddress import IPv6Address, ip_address
from urllib.parse import urlsplit

from . import alysis_cloud
from .branding import PRODUCT_NAME

_ALYSIS_TRIAL_PROXY_PATH = "/functions/v1/llm"
# Dedicated gateway hostname.
_ALYSIS_GATEWAY_HOSTS = frozenset({"api.alysiscode.com"})
_TOGETHER_API_HOSTS = frozenset({"api.together.ai", "api.together.xyz"})
_ZAI_CODING_PLAN_PATH = "/api/coding/paas/v4"
_CHATGPT_CODEX_PATH = "/backend-api/codex"

# Identify only Alibaba-owned Model Studio domains; substring checks can
# misclassify unrelated custom proxies containing the word "dashscope".
_DASHSCOPE_BASE_HOSTS = frozenset(
    {
        "dashscope.aliyuncs.com",
        "dashscope-intl.aliyuncs.com",
        "dashscope-us.aliyuncs.com",
    }
)
_ALIBABA_MODEL_STUDIO_SUFFIXES = (".dashscope.aliyuncs.com", ".maas.aliyuncs.com")

# What the UI calls the hosted gateway in place of its host. The gateway runs as
# a Supabase Edge Function, so its host is the Supabase project ref — an
# infrastructure id that reads like a leaked credential and changes whenever the
# gateway moves.
ALYSIS_GATEWAY_LABEL = f"{PRODUCT_NAME} gateway"


def is_loopback_endpoint(base_url: str | None) -> bool:
    """Recognize HTTP endpoints on this host without resolving arbitrary DNS names."""

    try:
        parsed = urlsplit(str(base_url or "").strip())
        if parsed.scheme not in {"http", "https"} or parsed.port == 0:
            return False
        host = (parsed.hostname or "").rstrip(".").casefold()
    except ValueError:
        return False
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    if isinstance(address, IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return address.is_loopback


def is_alysis_gateway_url(base_url: str | None) -> bool:
    """True when ``base_url`` points at the Alysis Code hosted LLM gateway."""

    raw = str(base_url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    host = (parsed.hostname or "").rstrip(".").casefold()
    try:
        configured = alysis_cloud.gateway_base_url()
        api_base = alysis_cloud.cloud_api_url()
    except alysis_cloud.AlysisCloudConfigError:
        configured = ""
        api_base = ""
    if configured and raw.rstrip("/") == configured.rstrip("/"):
        return True
    if api_base and raw.rstrip("/") == f"{api_base}/llm/v1":
        return True
    if host in _ALYSIS_GATEWAY_HOSTS:
        return True
    path = (parsed.path or "").casefold()
    return _ALYSIS_TRIAL_PROXY_PATH in path and (
        host == "supabase.co" or host.endswith(".supabase.co")
    )


def https_service_endpoint(base_url: str | None) -> tuple[str, str]:
    """Return the host and base path of a plain HTTPS service endpoint."""
    try:
        parts = urlsplit(str(base_url or "").strip())
        if (
            parts.scheme == "https"
            and parts.port in {None, 443}
            and parts.username is None
            and not parts.query
            and not parts.fragment
        ):
            return (parts.hostname or "").casefold(), parts.path.rstrip("/")
    except ValueError:
        pass
    return "", ""


def is_owned_alysis_gateway_url(base_url: str | None) -> bool:
    """Authorize routing hints only on the first-party production endpoints."""
    endpoint = https_service_endpoint(base_url)
    if endpoint[0] in _ALYSIS_GATEWAY_HOSTS:
        return endpoint[1] == "/v1"
    return endpoint == https_service_endpoint(f"{alysis_cloud.DEFAULT_CLOUD_API_URL}/llm/v1")


def is_together_api_url(base_url: str | None) -> bool:
    host, path = https_service_endpoint(base_url)
    return host in _TOGETHER_API_HOSTS and path == "/v1"


def display_host(base_url: str | None) -> str:
    """Host (and explicit port) of a base URL for display; ``""`` when there is none.

    Never ``netloc``: a base URL can carry credentials as userinfo
    (``https://user:token@proxy.example/v1``) and ``netloc`` keeps them.
    """

    raw = str(base_url or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    host = parsed.hostname or ""
    if not host:
        return ""
    if ":" in host:  # IPv6 literal: urlsplit strips the brackets
        host = f"[{host}]"
    try:
        port = parsed.port
    except ValueError:  # out-of-range or non-numeric port; the host is still useful
        port = None
    return host if port is None else f"{host}:{port}"


def display_endpoint(base_url: str | None) -> str:
    """Where a profile sends requests, as a short label for pickers and summaries."""

    if is_alysis_gateway_url(base_url):
        return ALYSIS_GATEWAY_LABEL
    return display_host(base_url)


def known_provider_key_from_base_url(base_url: str | None) -> str | None:
    """Classify provider-owned endpoints without guessing from arbitrary hosts.

    Callers deliberately retain their own fallback policies for unknown URLs.
    This function is only the shared truth table for provider endpoints whose
    host (and, where required, path) identifies a documented transport surface.
    """

    raw = str(base_url or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    host = (parsed.hostname or "").rstrip(".").casefold()
    path = (parsed.path or "").casefold()
    if not host:
        return None

    # The Alysis Code hosted proxy (the `llm` Supabase Edge Function, or a
    # reserved dedicated gateway host) forwards to DeepSeek upstream, so
    # provider-shaped behavior (limits, capabilities) mirrors DeepSeek's. (In
    # the retired MiMo-trial era the same path forwarded to OpenRouter; that
    # service no longer exists.)
    if is_alysis_gateway_url(raw):
        return "deepseek"
    if host in _DASHSCOPE_BASE_HOSTS or host.endswith(_ALIBABA_MODEL_STUDIO_SUFFIXES):
        return "qwen"
    if host == "openrouter.ai" or host.endswith(".openrouter.ai"):
        return "openrouter"
    if host == "api.openai.com":
        return "openai"
    # ChatGPT subscriptions use OpenAI Responses capabilities even though their
    # authentication and endpoint differ from the public API. Treating this as
    # an unknown "chatgpt" provider silently disables reasoning summaries.
    if host == "chatgpt.com" and (
        path == _CHATGPT_CODEX_PATH or path.startswith(f"{_CHATGPT_CODEX_PATH}/")
    ):
        return "openai"
    if (
        host.endswith(".openai.azure.com")
        or host.endswith(".cognitiveservices.azure.com")
        or host.endswith(".services.ai.azure.com")
    ):
        return "azure"
    if host == "api.deepseek.com" or host.endswith(".deepseek.com"):
        return "deepseek"
    if host == "integrate.api.nvidia.com":
        return "nvidia"
    if host == "api.z.ai" and (
        path == _ZAI_CODING_PLAN_PATH or path.startswith(f"{_ZAI_CODING_PLAN_PATH}/")
    ):
        return "zai_coding_plan"
    if host == "api.z.ai" and (path == "/api/paas/v4" or path.startswith("/api/paas/v4/")):
        return "zai"
    if host == "generativelanguage.googleapis.com":
        return "gemini"
    if host == "api.mistral.ai" or host.endswith(".mistral.ai"):
        return "mistral"
    if host in {"api.moonshot.ai", "api.moonshot.cn"}:
        return "moonshot"
    if host == "api.kimi.com":
        return "kimi-code"
    if host == "api.x.ai" or host == "x.ai" or host.endswith(".x.ai"):
        return "xai"
    return None


__all__ = [
    "ALYSIS_GATEWAY_LABEL",
    "display_endpoint",
    "display_host",
    "is_alysis_gateway_url",
    "known_provider_key_from_base_url",
]
