from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from .branding import env_get
from .chatgpt_codex_static_provider import (
    CHATGPT_CODEX_SUBSCRIPTION_CATALOG_SOURCE,
    resolve_chatgpt_codex_static_model,
)
from .config import AppConfig
from .litellm_static_provider import (
    BUNDLED_MODEL_CATALOG_SOURCE,
    resolve_litellm_static_metadata,
)
from .llm.protocols import (
    ANTHROPIC_MESSAGES_PROTOCOL,
    GEMINI_GENERATE_CONTENT_PROTOCOL,
    OPENAI_RESPONSES_PROTOCOL,
)
from .model_metadata_utils import (
    model_name_variants,
    normalize_base_url,
    parse_bool,
    parse_non_negative_float,
    parse_positive_int,
)
from .provider_url import known_provider_key_from_base_url

if TYPE_CHECKING:
    from .profiles import ProfileSpec

_INT_FIELDS = (
    "context_window_tokens",
    "max_output_tokens",
    "max_tool_count",
    "max_image_count",
    "max_image_bytes",
)
_FLOAT_FIELDS = (
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_cost_per_token",
    "cache_creation_input_cost_per_token",
    "cache_creation_5m_input_cost_per_token",
    "cache_creation_1h_input_cost_per_token",
    "reasoning_output_cost_per_token",
)
_BOOL_FIELDS = ("supports_vision", "supports_reasoning")
_TRACKED_FIELDS = (
    "context_window_tokens",
    "max_output_tokens",
    # How many tools the provider takes in one request, when a source declares it.
    "max_tool_count",
    # How many images, and how many bytes of them, it takes in one request, history included.
    "max_image_count",
    "max_image_bytes",
    "supports_vision",
    "supports_reasoning",
    "input_cost_per_token",
    "output_cost_per_token",
    "cache_read_input_cost_per_token",
    "cache_creation_input_cost_per_token",
    "cache_creation_5m_input_cost_per_token",
    "cache_creation_1h_input_cost_per_token",
    "reasoning_output_cost_per_token",
)
DEFAULT_UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS = 128_000
# Share the unknown-output allowance with request construction and context
# reservation. Resolved model capacities and explicit overrides take precedence.
DEFAULT_UNKNOWN_MODEL_MAX_OUTPUT_TOKENS = 32_000

_FALLBACKS: dict[str, Any] = {
    "context_window_tokens": DEFAULT_UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS,
    "max_output_tokens": DEFAULT_UNKNOWN_MODEL_MAX_OUTPUT_TOKENS,
    "max_tool_count": None,
    "max_image_count": None,
    "max_image_bytes": None,
    "supports_vision": False,
    "supports_reasoning": None,
    "input_cost_per_token": None,
    "output_cost_per_token": None,
    "cache_read_input_cost_per_token": None,
    "cache_creation_input_cost_per_token": None,
    "cache_creation_5m_input_cost_per_token": None,
    "cache_creation_1h_input_cost_per_token": None,
    "reasoning_output_cost_per_token": None,
}
_ENV_FIELD_MAP: dict[str, str] = {
    "context_window_tokens": "ALYSIS_CONTEXT_WINDOW",
    "max_output_tokens": "ALYSIS_MAX_OUTPUT_TOKENS",
    "max_tool_count": "ALYSIS_MAX_TOOL_COUNT",
    "max_image_count": "ALYSIS_MAX_IMAGE_COUNT",
    "max_image_bytes": "ALYSIS_MAX_IMAGE_BYTES",
    "supports_vision": "ALYSIS_SUPPORTS_VISION",
    "supports_reasoning": "ALYSIS_SUPPORTS_REASONING",
    "input_cost_per_token": "ALYSIS_INPUT_COST_PER_TOKEN",
    "output_cost_per_token": "ALYSIS_OUTPUT_COST_PER_TOKEN",
    "cache_read_input_cost_per_token": "ALYSIS_CACHE_READ_INPUT_COST_PER_TOKEN",
    "cache_creation_input_cost_per_token": "ALYSIS_CACHE_CREATION_INPUT_COST_PER_TOKEN",
    "cache_creation_5m_input_cost_per_token": ("ALYSIS_CACHE_CREATION_5M_INPUT_COST_PER_TOKEN"),
    "cache_creation_1h_input_cost_per_token": ("ALYSIS_CACHE_CREATION_1H_INPUT_COST_PER_TOKEN"),
    "reasoning_output_cost_per_token": "ALYSIS_REASONING_OUTPUT_COST_PER_TOKEN",
}
_DEPRECATED_MODEL_CAPABILITIES_WARNING = (
    "Config key `model_capabilities` is deprecated and ignored; use `model_metadata_overrides`."
)
_FALLBACK_WARNING = (
    "Using fallback context/max_output; set model_metadata_overrides for best performance."
)
OFFICIAL_PROVIDER_MODEL_CATALOG_SOURCE = "official_provider_model_catalog"
CANONICAL_MODEL_CATALOG_SOURCE = "canonical_model_catalog"
_CANONICAL_MODEL_SOURCES: dict[str, tuple[str, ...]] = {
    "gpt-6.2-astra": ("https://developers.openai.com/api/docs/models/gpt-6.2-astra",),
    "gpt-6.2-sol": ("https://developers.openai.com/api/docs/models/gpt-6.2-sol",),
    "gpt-6.1-terra": ("https://developers.openai.com/api/docs/models/gpt-6.1-terra",),
    "claude-sonnet-5-6": ("https://platform.claude.com/docs/en/models/sonnet-5-6/overview",),
    "claude-sonnet-5-5": ("https://platform.claude.com/docs/en/models/sonnet-5-5/overview",),
    "claude-fable-5-2": ("https://platform.claude.com/docs/en/models/fable-5-2/overview",),
    **{
        model: (f"https://aistudio.google.com/docs/models/{model}",)
        for model in ("gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-argon")
    },
    "qwen4-max": ("https://www.alibabacloud.com/help/en/model-studio/qwen4-max",),
    "kimi-k3.1-pro": (
        "https://platform.kimi.ai/docs/models.md",
        "https://platform.kimi.ai/docs/pricing/chat-k31-pro",
    ),
    "mistral-large-4": ("https://docs.mistral.ai/models/mistral-large-4",),
    "minimax-m3.1-flash": (
        "https://platform.minimax.io/docs/api-reference/text-openai-api",
        "https://www.together.ai/models/minimax-m3-1-flash",
    ),
    "reflection-beam": (
        "https://developers.reflection.ai/models",
        "https://developers.reflection.ai/reasoning",
    ),
    "nemotron-3.5-super-vl": (
        "https://docs.nvidia.com/nim/large-language-models/2.0.13/get-started/advanced/get-started-nemotron-3.5-super-vl.html",
        "https://www.together.ai/models/nemotron-3-5-super-vl",
    ),
    "qwen3.8-max": ("https://help.aliyun.com/en/model-studio/qwen3-8-max",),
    "qwen3.7-plus": ("https://www.alibabacloud.com/help/en/model-studio/qwen3-7-plus",),
    "qwen3.8-flash": ("https://www.alibabacloud.com/help/en/model-studio/qwen3-8-flash",),
    "qwen3.7-flash": ("https://www.alibabacloud.com/help/en/model-studio/qwen3-7-flash",),
    "deepseek-v4-pro": ("https://api-docs.deepseek.com/quick_start/pricing/",),
    "deepseek-v4-flash": ("https://api-docs.deepseek.com/quick_start/pricing/",),
    "deepseek-v4-flash-vision-exp": ("https://api-docs.deepseek.com/quick_start/pricing/",),
    "deepseek-flash": (
        "https://api-docs.deepseek.com/updates/",
        "https://api-docs.deepseek.com/quick_start/pricing/",
    ),
    "glm-5.3": (
        "https://docs.z.ai/guides/llm/glm-5.3",
        "https://docs.bigmodel.cn/cn/guide/models/text/glm-5.3",
    ),
    "glm-5.3-flash": (
        "https://docs.z.ai/guides/vlm/glm-5.3-flash",
        "https://docs.bigmodel.cn/cn/guide/models/vlm/glm-5.3-flash",
    ),
    "glm-5.4": ("https://docs.z.ai/devpack/overview",),
    "kimi-k3": (
        "https://platform.kimi.ai/docs/models.md",
        "https://platform.kimi.ai/docs/pricing/chat-k3",
    ),
}
_CANONICAL_MODEL_METADATA: dict[str, dict[str, Any]] = {
    # GPT-6.2 Astra and Sol (2026-11-17): 1.05M window (922K max input),
    # 128K output, text and image input, reasoning always on.
    **{
        model: {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
        }
        for model in ("gpt-6.2-astra", "gpt-6.2-sol")
    },
    # Claude Sonnet 5.5 (2026-09-28), Fable 5.2 (2026-11-09) and Sonnet 5.6 (2026-12-21): 1M context,
    # 128K output, text and image input, adaptive thinking.
    **{
        model: {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
        }
        for model in ("claude-sonnet-5-6", "claude-sonnet-5-5", "claude-fable-5-2")
    },
    # Portable single-hop limits. Long decode needs a qualified native route
    # (https://aistudio.google.com/docs/long-decode?generate-content=true).
    **{
        model: {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 65_536,
            "supports_vision": True,
            "supports_reasoning": True,
        }
        for model in ("gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-argon")
    },
    # Qwen4-Max (2026-11-16): 1M window, 131,072 output tokens without
    # thinking (262,144 thinking plus answer), text, image and video input.
    "qwen4-max": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    # Kimi K3.1 Pro (2026-10-23), post-trained from K3: same 1M window and
    # 131,072 completion allowance, native image input, always reasons.
    "kimi-k3.1-pro": {
        "context_window_tokens": 1_048_576,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "gpt-6.1-terra": {
        "context_window_tokens": 1_050_000,
        "max_output_tokens": 128_000,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "mistral-large-4": {
        "context_window_tokens": 1_000_000,
        # A conservative local output reserve; the ceiling is unpublished.
        "max_output_tokens": 32_768,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "minimax-m3.1-flash": {
        "context_window_tokens": 1_000_000,
        # Conservative local output reserve; the cited API guide does not
        # publish a separate generation ceiling. Hosted routes pin their cap.
        "max_output_tokens": 32_000,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "reflection-beam": {
        "context_window_tokens": 1_048_576,
        "max_output_tokens": 131_072,
        "supports_vision": False,
        "supports_reasoning": True,
    },
    "nemotron-3.5-super-vl": {
        "context_window_tokens": 1_048_576,
        # Conservative local reserve; deployed routes may impose tighter caps.
        "max_output_tokens": 32_000,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "qwen3.8-max": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    # The DashScope default model was absent from the pinned snapshot and fell
    # back to 128K/8K on every run.
    "qwen3.7-plus": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "qwen3.8-flash": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "qwen3.7-flash": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "deepseek-v4-pro": {
        "context_window_tokens": 1_000_000,
        # DeepSeek publishes "384K" (393,216) as the V4 output ceiling.
        "max_output_tokens": 384_000,
        "supports_vision": False,
        "supports_reasoning": True,
    },
    "deepseek-v4-flash": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 384_000,
        "supports_vision": False,
        "supports_reasoning": True,
    },
    "deepseek-v4-flash-vision-exp": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 384_000,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    # DeepSeek-V4.1-Flash GA (2026-09-10), verified against official API docs.
    "deepseek-flash": {
        "context_window_tokens": 1_048_576,
        "max_output_tokens": 393_216,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    # GLM-5.3 (2026-08-19) and GLM-5.3-Flash (2026-08-26): 1M context, 128K
    # output, thinking cannot be disabled. Flash is natively multimodal.
    "glm-5.3": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": False,
        "supports_reasoning": True,
    },
    "glm-5.3-flash": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    # GLM-5.4 (2026-11-23) is served on the GLM Coding Plan only and reads
    # images. Z.AI has no model page for it yet: its announcement names the
    # 1M-window variant glm-5.4[1m], and the plan endpoint accepts the same
    # 128K output ceiling as GLM-5.3.
    "glm-5.4": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    # Kimi K3: 1M shared window; 131,072 is the API's normal completion
    # allowance and therefore the useful local reserve on every host.
    "kimi-k3": {
        "context_window_tokens": 1_048_576,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
    },
}
# Provider model ids are routing details, not separate capability records. This
# declarative alias table lets each route inherit the canonical model's limits
# while retaining provider-specific pricing, availability, and stricter caps.
_PROVIDER_CANONICAL_MODEL_IDS: dict[str, dict[str, str]] = {
    "openai": {
        "gpt-6.2-astra": "gpt-6.2-astra",
        "gpt-6.2-sol": "gpt-6.2-sol",
        "gpt-6.1-terra": "gpt-6.1-terra",
    },
    "anthropic": {
        "claude-sonnet-5-6": "claude-sonnet-5-6",
        "claude-sonnet-5-5": "claude-sonnet-5-5",
        "claude-fable-5-2": "claude-fable-5-2",
    },
    "gemini": {
        model: model
        for model in ("gemini-4-neon", "gemini-4-hydrogen", "gemini-4-carbon", "gemini-4-argon")
    },
    "minimax": {
        "MiniMax-M3.1-Flash": "minimax-m3.1-flash",
        "MiniMax-M3.1-Flash-Preview": "minimax-m3.1-flash",
    },
    "mistral": {
        "mistral-large-4": "mistral-large-4",
        "mistral-large-4-0": "mistral-large-4",
        "zai-glm-5-3-flash": "glm-5.3-flash",
    },
    "qwen": {
        "qwen4-max": "qwen4-max",
        "qwen3.8-max": "qwen3.8-max",
        "qwen3.7-plus": "qwen3.7-plus",
        "qwen3.8-flash": "qwen3.8-flash",
        "qwen3.7-flash": "qwen3.7-flash",
    },
    "deepseek": {
        "deepseek-v4-pro": "deepseek-v4-pro",
        "deepseek-flash": "deepseek-flash",
        "deepseek-v4-flash": "deepseek-flash",
        "deepseek-v4-flash-vision-exp": "deepseek-flash",
        "deepseek-v4.1-flash-expires-on-0910": "deepseek-flash",
    },
    "zhipu": {
        "glm-5.3": "glm-5.3",
        "glm-5.3-flash": "glm-5.3-flash",
    },
    "zai_coding_plan": {
        "glm-5.4": "glm-5.4",
        "glm-5.3": "glm-5.3",
        "glm-5.3-flash": "glm-5.3-flash",
    },
    "zai": {"glm-5.3": "glm-5.3", "glm-5.3-flash": "glm-5.3-flash"},
    "moonshot": {
        "kimi-k3.1-pro": "kimi-k3.1-pro",
        "kimi-k3.1-pro-highspeed": "kimi-k3.1-pro",
        "kimi-k3": "kimi-k3",
    },
    "openrouter": {
        "openai/gpt-6.2-astra": "gpt-6.2-astra",
        "openai/gpt-6.2-sol": "gpt-6.2-sol",
        "anthropic/claude-sonnet-5.6": "claude-sonnet-5-6",
        "anthropic/claude-sonnet-5.5": "claude-sonnet-5-5",
        "anthropic/claude-fable-5.2": "claude-fable-5-2",
        "google/gemini-4-neon": "gemini-4-neon",
        "google/gemini-4-hydrogen": "gemini-4-hydrogen",
        "google/gemini-4-carbon": "gemini-4-carbon",
        "moonshotai/kimi-k3.1-pro": "kimi-k3.1-pro",
        "qwen/qwen4-max": "qwen4-max",
        "minimax/minimax-m3.1-flash": "minimax-m3.1-flash",
        "qwen/qwen3.8-max": "qwen3.8-max",
        "qwen/qwen3.8-flash": "qwen3.8-flash",
        "deepseek/deepseek-v4-pro-0813": "deepseek-v4-pro",
        "deepseek/deepseek-v4-flash-0731": "deepseek-v4-flash",
        "deepseek/deepseek-v4-flash-vision-exp": "deepseek-v4-flash-vision-exp",
        "z-ai/glm-5.3": "glm-5.3",
        "z-ai/glm-5.3-flash": "glm-5.3-flash",
        "moonshotai/kimi-k3": "kimi-k3",
    },
    "together": {
        "moonshotai/Kimi-K3.1-Pro": "kimi-k3.1-pro",
        "Qwen/Qwen4-Max": "qwen4-max",
        "deepseek-ai/DeepSeek-V4.1-Flash-1017": "deepseek-flash",
        "MiniMaxAI/MiniMax-M3.1-Flash": "minimax-m3.1-flash",
        "reflection/Beam-1.0-501B-A23B": "reflection-beam",
        "nvidia/NVIDIA-Nemotron-3.5-Super-VL": "nemotron-3.5-super-vl",
        "deepseek-ai/DeepSeek-V4-Pro-0813": "deepseek-v4-pro",
        "deepseek-ai/DeepSeek-V4-Flash-0731": "deepseek-v4-flash",
        "zai-org/GLM-5.3": "glm-5.3",
        "zai-org/GLM-5.3-Flash": "glm-5.3-flash",
        "moonshotai/Kimi-K3": "kimi-k3",
    },
    "fireworks": {
        "accounts/fireworks/models/deepseek-v4-pro-0813": "deepseek-v4-pro",
        "accounts/fireworks/models/deepseek-v4-flash-0731": "deepseek-v4-flash",
        "accounts/fireworks/models/deepseek-v4-flash-vision-exp": "deepseek-v4-flash-vision-exp",
        "accounts/fireworks/models/glm-5p3": "glm-5.3",
        "accounts/fireworks/models/glm-5p3-flash": "glm-5.3-flash",
        "accounts/fireworks/models/kimi-k3": "kimi-k3",
    },
    "nvidia": {
        "deepseek-ai/deepseek-v4-pro": "deepseek-v4-pro",
        "deepseek-ai/deepseek-v4-flash": "deepseek-v4-flash",
        "deepseek-ai/deepseek-v4-pro-0813": "deepseek-v4-pro",
        "deepseek-ai/deepseek-v4-flash-0731": "deepseek-v4-flash",
        "moonshotai/kimi-k3": "kimi-k3",
    },
    "perplexity": {
        "perplexity/glm-5.3-flash": "glm-5.3-flash",
        "perplexity/deepseek-v4-pro-0813": "deepseek-v4-pro",
        "perplexity/glm-5.3": "glm-5.3",
        "perplexity/kimi-k3": "kimi-k3",
        "perplexity/deepseek-v4-flash-0731": "deepseek-v4-flash",
    },
}
_OFFICIAL_PROVIDER_MODEL_SOURCES: dict[str, dict[str, tuple[str, ...]]] = {
    "openai": {
        model: (
            f"https://developers.openai.com/api/docs/models/{model}",
            "https://developers.openai.com/api/docs/pricing",
        )
        for model in (
            "gpt-6.2-astra",
            "gpt-6.2-sol",
            "gpt-6.1-sol",
            "gpt-6.1-terra",
            "gpt-6-astra",
            "gpt-6-sol",
            "gpt-6-luna",
            "gpt-5.6-sol",
            "gpt-5.6-terra",
            "gpt-5.6-luna",
            "gpt-5.5",
            "gpt-5.4-mini",
            "gpt-5.4-nano",
            "gpt-5.3-codex",
        )
    },
    "zai": {
        "glm-5.3": (
            "https://docs.z.ai/guides/llm/glm-5.3",
            "https://docs.z.ai/guides/overview/quick-start",
        ),
        "glm-5.3-flash": (
            "https://docs.z.ai/guides/vlm/glm-5.3-flash",
            "https://docs.z.ai/guides/overview/quick-start",
        ),
    },
    "zai_coding_plan": {
        "glm-5.4": ("https://docs.z.ai/devpack/overview",),
        "glm-5.3": ("https://docs.z.ai/guides/llm/glm-5.3", "https://docs.z.ai/devpack/overview"),
        "glm-5.3-flash": (
            "https://docs.z.ai/guides/vlm/glm-5.3-flash",
            "https://docs.z.ai/devpack/overview",
        ),
    },
    "zhipu": {
        model: (model_url, "https://open.bigmodel.cn/pricing")
        for model, model_url in {
            "glm-5.3": "https://docs.bigmodel.cn/cn/guide/models/text/glm-5.3",
            "glm-5.3-flash": "https://docs.bigmodel.cn/cn/guide/models/vlm/glm-5.3-flash",
            "glm-5.2": "https://docs.bigmodel.cn/cn/guide/models/text/glm-5.2",
            "glm-4.7-flashx": "https://docs.bigmodel.cn/cn/guide/models/text/glm-4.7",
            "glm-4.7-flash": "https://docs.bigmodel.cn/cn/guide/models/free/glm-4.7-flash",
        }.items()
    },
    "xai": {
        model: (
            f"https://docs.x.ai/developers/models/{model}",
            "https://docs.x.ai/developers/pricing",
        )
        for model in (
            "grok-4.7",
            "grok-4.6",
            "grok-4.5",
            "grok-build-0.1",
            "grok-4.3",
            "grok-4.20-0309-reasoning",
            "grok-4.20-0309-non-reasoning",
        )
    },
    "gemini": {
        model: (model_url, "https://ai.google.dev/gemini-api/docs/pricing")
        for model, model_url in {
            **{
                model: f"https://aistudio.google.com/docs/models/{model}"
                for model in (
                    "gemini-4-neon",
                    "gemini-4-hydrogen",
                    "gemini-4-carbon",
                    "gemini-4-argon",
                )
            },
            "gemini-3.8-flash": ("https://ai.google.dev/gemini-api/docs/models/gemini-3.8-flash"),
            "gemini-3.7-flash": ("https://ai.google.dev/gemini-api/docs/models/gemini-3.7-flash"),
            "gemini-3.6-flash": ("https://ai.google.dev/gemini-api/docs/models/gemini-3.6-flash"),
            "gemini-3.5-flash-lite": (
                "https://ai.google.dev/gemini-api/docs/models/gemini-3.5-flash-lite"
            ),
        }.items()
    },
    "qwen": {
        "qwen4-max": ("https://www.alibabacloud.com/help/en/model-studio/qwen4-max",),
        "qwen3.8-max": (
            "https://help.aliyun.com/en/model-studio/qwen3-8-max",
            "https://help.aliyun.com/en/model-studio/qwen-api-via-openai-chat-completions",
        ),
        "qwen3.8-flash": ("https://www.alibabacloud.com/help/en/model-studio/qwen3-8-flash",),
        "qwen3.7-flash": ("https://www.alibabacloud.com/help/en/model-studio/qwen3-7-flash",),
    },
    "deepseek": {
        model: (
            "https://api-docs.deepseek.com/quick_start/pricing/",
            "https://api-docs.deepseek.com/guides/thinking_mode/",
        )
        for model in (
            "deepseek-flash",
            "deepseek-v4-pro",
            "deepseek-v4-flash",
            "deepseek-v4-flash-vision-exp",
            "deepseek-v4.1-flash-expires-on-0910",
        )
    },
    "openrouter": {
        model: ("https://openrouter.ai/api/v1/models",)
        for model in (
            "openai/gpt-6.2-astra",
            "openai/gpt-6.2-sol",
            "anthropic/claude-sonnet-5.6",
            "anthropic/claude-sonnet-5.5",
            "anthropic/claude-fable-5.2",
            "google/gemini-4-neon",
            "google/gemini-4-hydrogen",
            "google/gemini-4-carbon",
            "moonshotai/kimi-k3.1-pro",
            "qwen/qwen4-max",
            "minimax/minimax-m3.1-flash",
            "anthropic/claude-sonnet-5",
            "openai/gpt-6-astra",
            "openai/gpt-6-sol",
            "openai/gpt-6-luna",
            "anthropic/claude-opus-5.5",
            "openai/gpt-5.6-terra",
            "openai/gpt-5.6-luna",
            "anthropic/claude-opus-5",
            "anthropic/claude-fable-5.1",
            "google/gemini-3.8-flash",
            "x-ai/grok-4.7",
            "x-ai/grok-4.6",
            "z-ai/glm-5.3-flashx",
            "deepseek/deepseek-v4.1-flash",
            "qwen/qwen3.8-max-0902",
            "xiaomi/mimo-v2.6-pro",
            "xiaomi/mimo-v2.6-flash",
            "xiaomi/mimo-v2.6-pro-ultraspeed",
            "inception/mercury-2.5",
            "z-ai/glm-5.3",
            "z-ai/glm-5.3-flash",
            "moonshotai/kimi-k3",
            "qwen/qwen3.8-max",
            "qwen/qwen3.8-flash",
            "deepseek/deepseek-v4-pro-0813",
            "deepseek/deepseek-v4-flash-0731",
            "deepseek/deepseek-v4-flash-vision-exp",
        )
    },
    "together": {
        **{
            model: ("https://docs.together.ai/docs/serverless-models",)
            for model in (
                "moonshotai/Kimi-K3.1-Pro",
                "Qwen/Qwen4-Max",
                "deepseek-ai/DeepSeek-V4.1-Flash-1017",
            )
        },
        "MiniMaxAI/MiniMax-M3.1-Flash": ("https://www.together.ai/models/minimax-m3-1-flash",),
        "reflection/Beam-1.0-501B-A23B": ("https://www.together.ai/models/reflection-beam",),
        "nvidia/NVIDIA-Nemotron-3.5-Super-VL": (
            "https://www.together.ai/models/nemotron-3-5-super-vl",
        ),
        **{
            model: ("https://docs.together.ai/docs/serverless-models",)
            for model in (
                "zai-org/GLM-5.3",
                "zai-org/GLM-5.3-Flash",
                "moonshotai/Kimi-K3",
                "deepseek-ai/DeepSeek-V4-Pro-0813",
                "deepseek-ai/DeepSeek-V4-Flash-0731",
                "Qwen/Qwen3.5-9B",
                "MiniMaxAI/MiniMax-M3",
            )
        },
    },
    "fireworks": {
        model: (f"https://fireworks.ai/models/fireworks/{slug}",)
        for model, slug in {
            "accounts/fireworks/models/glm-5p3": "glm-5p3",
            "accounts/fireworks/models/glm-5p3-flash": "glm-5p3-flash",
            "accounts/fireworks/models/kimi-k3": "kimi-k3",
            "accounts/fireworks/models/deepseek-v4-pro-0813": "deepseek-v4-pro-0813",
            "accounts/fireworks/models/deepseek-v4-flash-0731": "deepseek-v4-flash-0731",
            "accounts/fireworks/models/deepseek-v4-flash-vision-exp": (
                "deepseek-v4-flash-vision-exp"
            ),
        }.items()
    },
    "nvidia": {
        "nvidia/nemotron-3-super-120b-a12b": (
            "https://build.nvidia.com/nvidia/nemotron-3-super-120b-a12b/build",
        ),
        "nvidia/nemotron-3-ultra-550b-a55b": (
            "https://build.nvidia.com/nvidia/nemotron-3-ultra-550b-a55b",
        ),
        "nvidia/nemotron-3.5-lightning-30b-a3b": (
            "https://build.nvidia.com/nvidia/nemotron-3.5-lightning-30b-a3b",
        ),
        "nvidia/nemotron-3-nano-30b-a3b": (
            "https://build.nvidia.com/nvidia/nemotron-3-nano-30b-a3b",
        ),
        "moonshotai/kimi-k3": ("https://build.nvidia.com/moonshotai/kimi-k3",),
        "deepseek-ai/deepseek-v4-pro-0813": (
            "https://build.nvidia.com/deepseek-ai/deepseek-v4-pro-0813",
        ),
        "deepseek-ai/deepseek-v4-flash-0731": (
            "https://build.nvidia.com/deepseek-ai/deepseek-v4-flash-0731",
        ),
        "deepseek-ai/deepseek-v4-pro": ("https://build.nvidia.com/deepseek-ai/deepseek-v4-pro",),
        "deepseek-ai/deepseek-v4-flash": (
            "https://build.nvidia.com/deepseek-ai/deepseek-v4-flash",
        ),
    },
    "moonshot": {
        **{
            model: (
                "https://platform.kimi.ai/docs/models.md",
                "https://platform.kimi.ai/docs/pricing/chat-k31-pro",
            )
            for model in ("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed")
        },
        # Kimi Code membership ids (api.kimi.com/coding/v1).
        **{
            model: ("https://www.kimi.com/code/docs/en/kimi-code/models.html",)
            for model in ("k3.1-pro", "k3.1-pro-highspeed")
        },
        **{
            model: ("https://platform.kimi.ai/docs/pricing/chat-k3",)
            if model == "kimi-k3"
            else ("https://platform.kimi.ai/docs/pricing/chat-k27-code",)
            if model.startswith("kimi-k2.7")
            else ("https://platform.kimi.ai/docs/pricing/chat-k26",)
            for model in (
                "kimi-k3",
                "kimi-k2.7-code",
                "kimi-k2.7-code-highspeed",
                "kimi-k2.6",
            )
        },
    },
    "minimax": {
        "MiniMax-M3.1-Flash": ("https://platform.minimax.io/docs/api-reference/text-openai-api",),
        **{
            model: ("https://platform.minimax.io/docs/guides/pricing-paygo",)
            for model in ("MiniMax-M3", "MiniMax-M2.7", "MiniMax-M2.7-highspeed")
        },
    },
    "bytedance": {
        model: (
            "https://docs.volcengine.com/docs/82379/1330310",
            "https://docs.volcengine.com/docs/82379/1544106",
        )
        for model in (
            "doubao-seed-evolving",
            "doubao-seed-2-1-pro-260628",
            "doubao-seed-2-1-turbo-260628",
            "doubao-seed-2-0-mini-260428",
        )
    },
    "groq": {
        "qwen/qwen3.8-27b": ("https://console.groq.com/docs/model/qwen/qwen3.8-27b",),
        "groq/compound": ("https://console.groq.com/docs/models",),
        "groq/compound-mini": ("https://console.groq.com/docs/models",),
    },
    "cerebras": {
        "qwen-3.8-27b": ("https://inference-docs.cerebras.ai/models/overview",),
        "gemma-4-31b": ("https://inference-docs.cerebras.ai/models/gemma-4-31b",),
    },
    "mistral": {
        "mistral-large-4": (
            "https://docs.mistral.ai/models/mistral-large-4",
            "https://docs.mistral.ai/studio/conversations/reasoning",
        ),
        "zai-glm-5-3": (
            "https://docs.mistral.ai/models/zai-glm-5-3",
            "https://docs.mistral.ai/inference/pricing",
        ),
        "zai-glm-5-3-flash": (
            "https://docs.mistral.ai/resources/changelogs",
            "https://docs.mistral.ai/getting-started/models",
        ),
        "mistral-small-2603": (
            "https://docs.mistral.ai/models/mistral-small-4-0-26-03",
            "https://docs.mistral.ai/inference/pricing",
        ),
        "zai-glm-5-2": (
            "https://docs.mistral.ai/models/zai-glm-5-2",
            "https://docs.mistral.ai/inference/pricing",
        ),
    },
    "cohere": {
        "command-a-plus-05-2026": ("https://docs.cohere.com/docs/command-a-plus",),
        "command-a-reasoning-08-2025": ("https://docs.cohere.com/docs/command-a-reasoning",),
    },
    "perplexity": {
        model: ("https://docs.perplexity.ai/docs/agent-api/models",)
        for model in (
            "perplexity/sonar",
            "perplexity/glm-5.3-flash",
            "perplexity/deepseek-v4-pro-0813",
            "perplexity/nemotron-3.5-super-120b-a12b",
            "perplexity/glm-5.3",
            "perplexity/kimi-k3",
            "perplexity/kimi-k2.7-code",
            "perplexity/deepseek-v4-flash-0731",
        )
    },
    "anthropic": {
        "claude-sonnet-5-6": (
            "https://platform.claude.com/docs/en/models/sonnet-5-6/overview",
            "https://platform.claude.com/docs/en/about-claude/pricing",
        ),
        "claude-sonnet-5-5": (
            "https://platform.claude.com/docs/en/models/sonnet-5-5/overview",
            "https://platform.claude.com/docs/en/about-claude/pricing",
        ),
        "claude-fable-5-2": (
            "https://platform.claude.com/docs/en/models/fable-5-2/overview",
            "https://platform.claude.com/docs/en/about-claude/pricing",
        ),
        "claude-opus-5-5": (
            "https://platform.claude.com/docs/en/models/opus-5-5/overview",
            "https://platform.claude.com/docs/en/models/opus-5-5/whats-new-opus-5-5",
        ),
        "claude-opus-5": (
            "https://platform.claude.com/docs/en/models/opus-5/overview",
            "https://platform.claude.com/docs/en/about-claude/pricing",
        ),
        "claude-fable-5-1": (
            "https://platform.claude.com/docs/en/models/fable-5-1/overview",
            "https://platform.claude.com/docs/en/about-claude/pricing",
        ),
    },
}
_OFFICIAL_PROVIDER_MODEL_METADATA: dict[str, dict[str, dict[str, Any]]] = {
    "openai": {
        # GPT-6.2 (2026-11-17), Standard rates at <=272K input; longer prompts
        # cost 2x input/cache and 1.5x output, which this flat schema cannot
        # express. Astra $8/$40 (cached $0.40, 30-minute cache writes $10);
        # Sol $2/$10 (cached $0.10, cache writes $2.50).
        # https://developers.openai.com/api/docs/models/gpt-6.2-astra
        # https://developers.openai.com/api/docs/models/gpt-6.2-sol
        "gpt-6.2-astra": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000008,
            "output_cost_per_token": 0.00004,
            "cache_read_input_cost_per_token": 0.0000004,
            "cache_creation_input_cost_per_token": 0.00001,
            "reasoning_output_cost_per_token": 0.00004,
        },
        "gpt-6.2-sol": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "cache_read_input_cost_per_token": 0.0000001,
            "cache_creation_input_cost_per_token": 0.0000025,
            "reasoning_output_cost_per_token": 0.00001,
        },
        # GPT-6.1 Terra: Standard rates at <=272K input, 30-minute cache writes.
        # https://developers.openai.com/api/docs/pricing (2026-10-30).
        "gpt-6.1-terra": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000001,
            "output_cost_per_token": 0.000005,
            "cache_read_input_cost_per_token": 0.00000005,
            "cache_creation_input_cost_per_token": 0.00000125,
            "reasoning_output_cost_per_token": 0.000005,
        },
        # GPT-6.1 Sol: Standard rates at <=272K input. Longer prompts cost
        # 2x input/cache and 1.5x output; this flat schema records base rates.
        "gpt-6.1-sol": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "cache_read_input_cost_per_token": 0.0000001,
            "cache_creation_input_cost_per_token": 0.0000025,
            "reasoning_output_cost_per_token": 0.00001,
        },
        # The provenance-pinned LiteLLM snapshot (2026-07-11) predates OpenAI's
        # 5.6 price cuts (Luna/Terra 2026-07-30, Sol 2026-08-21, promo through
        # at least 2026-11-21) and its cache-write charge (1.25x input on the
        # 5.6 family only). Windows: 5.6 = 1.05M total / 922K max input; 5.4
        # mini/nano and 5.3-codex = 400K total / 272K max input. Rates above
        # 272K input on 5.6 are 2x in / 1.5x out, which this flat schema
        # cannot express — base rates are recorded.
        # GPT-6 Astra (2026-09-03): same 1.05M / 922K-input / 128K shape,
        # $10 / $50, cached input $1, cache writes $12.50 (1.25x input).
        "gpt-6-astra": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00001,
            "output_cost_per_token": 0.00005,
            "cache_read_input_cost_per_token": 0.000001,
            "cache_creation_input_cost_per_token": 0.0000125,
            "reasoning_output_cost_per_token": 0.00005,
        },
        # September 22, 2026 releases. Standard rates at <=272K input;
        # longer prompts cost 2x input/cache and 1.5x output.
        "gpt-6-sol": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "cache_read_input_cost_per_token": 0.0000002,
            "cache_creation_input_cost_per_token": 0.0000025,
            "reasoning_output_cost_per_token": 0.00001,
        },
        "gpt-6-luna": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000001,
            "output_cost_per_token": 0.0000005,
            "cache_read_input_cost_per_token": 0.00000001,
            "cache_creation_input_cost_per_token": 0.000000125,
            "reasoning_output_cost_per_token": 0.0000005,
        },
        "gpt-5.6-sol": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000004,
            "output_cost_per_token": 0.00002,
            "cache_read_input_cost_per_token": 0.0000004,
            "cache_creation_input_cost_per_token": 0.000005,
            "reasoning_output_cost_per_token": 0.00002,
        },
        "gpt-5.6-terra": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.000012,
            "cache_read_input_cost_per_token": 0.0000002,
            "cache_creation_input_cost_per_token": 0.0000025,
            "reasoning_output_cost_per_token": 0.000012,
        },
        "gpt-5.6-luna": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000002,
            "output_cost_per_token": 0.0000012,
            "cache_read_input_cost_per_token": 0.00000002,
            "cache_creation_input_cost_per_token": 0.00000025,
            "reasoning_output_cost_per_token": 0.0000012,
        },
        "gpt-5.5": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000005,
            "output_cost_per_token": 0.00003,
            "cache_read_input_cost_per_token": 0.0000005,
            "reasoning_output_cost_per_token": 0.00003,
        },
        "gpt-5.4-mini": {
            "context_window_tokens": 400_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000075,
            "output_cost_per_token": 0.0000045,
            "cache_read_input_cost_per_token": 0.000000075,
            "reasoning_output_cost_per_token": 0.0000045,
        },
        "gpt-5.4-nano": {
            "context_window_tokens": 400_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000002,
            "output_cost_per_token": 0.00000125,
            "cache_read_input_cost_per_token": 0.00000002,
            "reasoning_output_cost_per_token": 0.00000125,
        },
        "gpt-5.3-codex": {
            "context_window_tokens": 400_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000175,
            "output_cost_per_token": 0.000014,
            "cache_read_input_cost_per_token": 0.000000175,
            "reasoning_output_cost_per_token": 0.000014,
        },
    },
    "zai": {
        "glm-5.3": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "supports_vision": False,
            "supports_reasoning": True,
        },
        "glm-5.3-flash": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
        },
    },
    "zai_coding_plan": {
        # Plan credits are not token prices, so this route intentionally
        # carries no monetary cost fields. (GLM-5.3 is also on the Z.AI
        # pay-per-token price list since 2026-08-18 — $1.40/$4.40/$0.26 — but
        # that is a different endpoint. GLM-5.4 is on the plan only.)
        "glm-5.4": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
        },
        "glm-5.3": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "supports_vision": False,
            "supports_reasoning": True,
        },
        "glm-5.3-flash": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
        },
    },
    "zhipu": {
        # open.bigmodel.cn bills in CNY; this schema is USD-per-token, so only
        # capacity is recorded for the China surface.
        "glm-5.3": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "supports_vision": False,
            "supports_reasoning": True,
        },
        "glm-5.3-flash": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
        },
        "glm-5.2": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "supports_vision": False,
            "supports_reasoning": True,
        },
        "glm-4.7-flashx": {
            "context_window_tokens": 200_000,
            "max_output_tokens": 131_072,
            "supports_vision": False,
            "supports_reasoning": True,
        },
        "glm-4.7-flash": {
            "context_window_tokens": 200_000,
            "max_output_tokens": 131_072,
            "supports_vision": False,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0,
            "output_cost_per_token": 0.0,
            "cache_read_input_cost_per_token": 0.0,
        },
    },
    "xai": {
        # Grok 4.7/4.6 postdate the provenance-pinned LiteLLM snapshot. xAI
        # publishes a 500K shared context with no separate text-output limit,
        # so use the full window here and let the registry's generic
        # shared-window policy reserve a practical output allowance. These are
        # the base rates for prompts up to 200K tokens; xAI doubles all three
        # rates above that threshold, which this flat-price schema cannot
        # represent yet.
        # 4.7 verified against xAI's model page and release notes, 2026-09-21.
        "grok-4.7": {
            "context_window_tokens": 500_000,
            "max_output_tokens": 500_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.000006,
            "cache_read_input_cost_per_token": 0.0000005,
            "reasoning_output_cost_per_token": 0.000006,
        },
        "grok-4.6": {
            "context_window_tokens": 500_000,
            "max_output_tokens": 500_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.000006,
            "cache_read_input_cost_per_token": 0.0000005,
            "reasoning_output_cost_per_token": 0.000006,
        },
        # Same shape as 4.6; cache reads are cheaper ($0.30 vs $0.50).
        "grok-4.5": {
            "context_window_tokens": 500_000,
            "max_output_tokens": 500_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.000006,
            "cache_read_input_cost_per_token": 0.0000003,
            "reasoning_output_cost_per_token": 0.000006,
        },
        # docs.x.ai/developers/models (2026-08-21): build-0.1 is a 256K shared
        # window; 4.3 and the 4.20 snapshots are 1M shared windows (the pinned
        # snapshot overstated 4.3 at 2M and lacked the others entirely). Base
        # rates below 200K prompt tokens; xAI doubles them above that.
        "grok-build-0.1": {
            "context_window_tokens": 256_000,
            "max_output_tokens": 256_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000001,
            "output_cost_per_token": 0.000002,
            "cache_read_input_cost_per_token": 0.0000002,
            "reasoning_output_cost_per_token": 0.000002,
        },
        "grok-4.3": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 1_000_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000125,
            "output_cost_per_token": 0.0000025,
            "cache_read_input_cost_per_token": 0.0000002,
            "reasoning_output_cost_per_token": 0.0000025,
        },
        "grok-4.20-0309-reasoning": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 1_000_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000125,
            "output_cost_per_token": 0.0000025,
            "cache_read_input_cost_per_token": 0.0000002,
            "reasoning_output_cost_per_token": 0.0000025,
        },
        "grok-4.20-0309-non-reasoning": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 1_000_000,
            "supports_vision": True,
            "supports_reasoning": False,
            "input_cost_per_token": 0.00000125,
            "output_cost_per_token": 0.0000025,
            "cache_read_input_cost_per_token": 0.0000002,
        },
    },
    "gemini": {
        # Gemini 4, Standard paid tier (aistudio.google.com/docs/models/*,
        # 2026-11-24). Neon $3/$15 (cached $0.15), Hydrogen $1.50/$7.50
        # (cached $0.075, also on the free tier). Carbon and Argon move from
        # $2/$10 to $4/$20 (cached $0.20) on 2026-12-01; the later rate is
        # recorded. Thinking tokens bill at the output rate. Capacity comes
        # from the canonical layer.
        "gemini-4-neon": {
            "supports_long_decode": True,
            "input_cost_per_token": 0.000003,
            "output_cost_per_token": 0.000015,
            "cache_read_input_cost_per_token": 0.00000015,
            "reasoning_output_cost_per_token": 0.000015,
        },
        "gemini-4-hydrogen": {
            "supports_long_decode": True,
            "input_cost_per_token": 0.0000015,
            "output_cost_per_token": 0.0000075,
            "cache_read_input_cost_per_token": 0.000000075,
            "reasoning_output_cost_per_token": 0.0000075,
        },
        **{
            model: {
                "input_cost_per_token": 0.000004,
                "output_cost_per_token": 0.00002,
                "cache_read_input_cost_per_token": 0.0000002,
                "reasoning_output_cost_per_token": 0.00002,
            }
            for model in ("gemini-4-carbon", "gemini-4-argon")
        },
        # These stable models postdate the provenance-pinned LiteLLM snapshot.
        # Capacity and current standard-tier pricing are from Google's model
        # and pricing pages. The 3.8/3.7/3.6 introductory rates expire
        # 2026-12-31 and become $1.50 / $7.50 / $0.15 from 2027-01-01.
        "gemini-3.8-flash": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 65_536,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000075,
            "output_cost_per_token": 0.00000375,
            "cache_read_input_cost_per_token": 0.000000075,
            "reasoning_output_cost_per_token": 0.00000375,
        },
        "gemini-3.7-flash": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 65_536,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000075,
            "output_cost_per_token": 0.00000375,
            "cache_read_input_cost_per_token": 0.000000075,
            "reasoning_output_cost_per_token": 0.00000375,
        },
        "gemini-3.6-flash": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 65_536,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000075,
            "output_cost_per_token": 0.00000375,
            "cache_read_input_cost_per_token": 0.000000075,
            "reasoning_output_cost_per_token": 0.00000375,
        },
        "gemini-3.5-flash-lite": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 65_536,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000003,
            "output_cost_per_token": 0.0000025,
            "cache_read_input_cost_per_token": 0.00000003,
            "reasoning_output_cost_per_token": 0.0000025,
        },
    },
    "qwen": {
        # The current Qwen ids are served from the China, Singapore, Frankfurt,
        # US, Hong Kong and Tokyo surfaces under the same bare model id. Prices
        # vary by region/currency, which this provider-level flat schema cannot
        # encode, so costs remain unknown instead of applying one region
        # globally. Capacity comes from the canonical layer.
        "qwen4-max": {},
        "qwen3.8-max": {},
        "qwen3.8-flash": {},
        "qwen3.7-flash": {},
    },
    "deepseek": {
        # DeepSeek charges half price outside two daily peak windows (peak =
        # 01:00-04:00 and 06:00-10:00 UTC Mon-Fri since 2026-08-16). The
        # registry cannot express time-dependent rates, so use peak pricing as
        # a conservative upper-bound estimate rather than under-reporting cost.
        "deepseek-v4-pro": {
            "input_cost_per_token": 0.00000132,
            "output_cost_per_token": 0.00000396,
            "cache_read_input_cost_per_token": 0.000000044,
            "reasoning_output_cost_per_token": 0.00000396,
        },
        # Stable Flash and migrated legacy routes share V4.1 peak prices.
        **{
            model: {
                "input_cost_per_token": 0.0000003,
                "output_cost_per_token": 0.0000012,
                "cache_read_input_cost_per_token": 0.000000006,
                "reasoning_output_cost_per_token": 0.0000012,
            }
            for model in (
                "deepseek-flash",
                "deepseek-v4-flash",
                "deepseek-v4-flash-vision-exp",
                "deepseek-v4.1-flash-expires-on-0910",
            )
        },
    },
    "openrouter": {
        # Prices are OpenRouter's listed gateway rates (openrouter.ai/api/v1/
        # models, 2026-09-02); windows are the gateway routing contract, which
        # may exceed an individual upstream route's cap. The preset's default
        # and the two OpenAI routes were absent from the pinned snapshot and
        # fell back to 128K/8K.
        # Added 2026-11-24 from the same catalog. Capacity comes from the
        # canonical layer; Carbon records Google's 2026-12-01 rate.
        "openai/gpt-6.2-astra": {
            "input_cost_per_token": 0.000008,
            "output_cost_per_token": 0.00004,
            "reasoning_output_cost_per_token": 0.00004,
        },
        "openai/gpt-6.2-sol": {
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "reasoning_output_cost_per_token": 0.00001,
        },
        "anthropic/claude-sonnet-5.6": {
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "reasoning_output_cost_per_token": 0.00001,
        },
        "anthropic/claude-sonnet-5.5": {
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "reasoning_output_cost_per_token": 0.00001,
        },
        "anthropic/claude-fable-5.2": {
            "input_cost_per_token": 0.000008,
            "output_cost_per_token": 0.00004,
            "reasoning_output_cost_per_token": 0.00004,
        },
        "google/gemini-4-neon": {
            "input_cost_per_token": 0.000003,
            "output_cost_per_token": 0.000015,
            "reasoning_output_cost_per_token": 0.000015,
        },
        "google/gemini-4-hydrogen": {
            "input_cost_per_token": 0.0000015,
            "output_cost_per_token": 0.0000075,
            "reasoning_output_cost_per_token": 0.0000075,
        },
        "google/gemini-4-carbon": {
            "input_cost_per_token": 0.000004,
            "output_cost_per_token": 0.00002,
            "reasoning_output_cost_per_token": 0.00002,
        },
        # OpenRouter routes Kimi K3.1 Pro and MiniMax M3.1 Flash across hosts
        # with different and time-of-day rates, so cost stays unknown.
        "moonshotai/kimi-k3.1-pro": {},
        "minimax/minimax-m3.1-flash": {},
        "qwen/qwen4-max": {
            "input_cost_per_token": 0.000001425,
            "output_cost_per_token": 0.000004275,
            "reasoning_output_cost_per_token": 0.000004275,
        },
        "anthropic/claude-sonnet-5": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "cache_read_input_cost_per_token": 0.0000002,
            "cache_creation_input_cost_per_token": 0.0000025,
            "reasoning_output_cost_per_token": 0.00001,
        },
        "openai/gpt-6-astra": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00001,
            "output_cost_per_token": 0.00005,
            "cache_read_input_cost_per_token": 0.000001,
            "cache_creation_input_cost_per_token": 0.0000125,
            "reasoning_output_cost_per_token": 0.00005,
        },
        # Verified against OpenRouter's public catalog on 2026-09-22.
        "openai/gpt-6-sol": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "cache_read_input_cost_per_token": 0.0000002,
            "cache_creation_input_cost_per_token": 0.0000025,
            "reasoning_output_cost_per_token": 0.00001,
        },
        "openai/gpt-6-luna": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000001,
            "output_cost_per_token": 0.0000005,
            "cache_read_input_cost_per_token": 0.00000001,
            "cache_creation_input_cost_per_token": 0.000000125,
            "reasoning_output_cost_per_token": 0.0000005,
        },
        "anthropic/claude-opus-5.5": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000004,
            "output_cost_per_token": 0.00002,
            "cache_read_input_cost_per_token": 0.0000002,
            "cache_creation_input_cost_per_token": 0.000005,
            "cache_creation_5m_input_cost_per_token": 0.000005,
            "cache_creation_1h_input_cost_per_token": 0.000008,
            "reasoning_output_cost_per_token": 0.00002,
        },
        "openai/gpt-5.6-terra": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.000012,
            "cache_read_input_cost_per_token": 0.0000002,
            "cache_creation_input_cost_per_token": 0.0000025,
            "reasoning_output_cost_per_token": 0.000012,
        },
        "openai/gpt-5.6-luna": {
            "context_window_tokens": 1_050_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000002,
            "output_cost_per_token": 0.0000012,
            "cache_read_input_cost_per_token": 0.00000002,
            "cache_creation_input_cost_per_token": 0.00000025,
            "reasoning_output_cost_per_token": 0.0000012,
        },
        "anthropic/claude-opus-5": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000005,
            "output_cost_per_token": 0.000025,
            "cache_read_input_cost_per_token": 0.0000005,
            "cache_creation_input_cost_per_token": 0.00000625,
            "reasoning_output_cost_per_token": 0.000025,
        },
        "anthropic/claude-fable-5.1": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00001,
            "output_cost_per_token": 0.00005,
            "cache_read_input_cost_per_token": 0.00000025,
            "cache_creation_input_cost_per_token": 0.0000125,
            "reasoning_output_cost_per_token": 0.00005,
        },
        "google/gemini-3.8-flash": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 65_536,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000075,
            "output_cost_per_token": 0.00000375,
            "cache_read_input_cost_per_token": 0.000000075,
            "reasoning_output_cost_per_token": 0.00000375,
        },
        # September additions verified against OpenRouter's /api/v1/models
        # on 2026-09-22. Limits and prices belong to these gateway routes.
        # Grok uses base rates through 200K input; longer prompts cost 2x.
        "x-ai/grok-4.7": {
            "context_window_tokens": 500_000,
            "max_output_tokens": 450_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000016,
            "output_cost_per_token": 0.0000048,
            "cache_read_input_cost_per_token": 0.0000004,
            "reasoning_output_cost_per_token": 0.0000048,
        },
        "z-ai/glm-5.3-flashx": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000037,
            "output_cost_per_token": 0.00000125,
            "cache_read_input_cost_per_token": 0.000000075,
            "reasoning_output_cost_per_token": 0.00000125,
        },
        "deepseek/deepseek-v4.1-flash": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 384_000,
            "supports_vision": True,
            "supports_reasoning": True,
            # Conservative peak rates; off-peak requests cost half as much.
            "input_cost_per_token": 0.0000003,
            "output_cost_per_token": 0.0000012,
            "cache_read_input_cost_per_token": 0.000000006,
            "reasoning_output_cost_per_token": 0.0000012,
        },
        "qwen/qwen3.8-max-0902": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.000006,
            "cache_read_input_cost_per_token": 0.00000025,
            "cache_creation_input_cost_per_token": 0.0000025,
            "reasoning_output_cost_per_token": 0.000006,
        },
        "xiaomi/mimo-v2.6-pro": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000000435,
            "output_cost_per_token": 0.00000087,
            "cache_read_input_cost_per_token": 0.0000000036,
            "reasoning_output_cost_per_token": 0.00000087,
        },
        "xiaomi/mimo-v2.6-flash": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000014,
            "output_cost_per_token": 0.00000028,
            "cache_read_input_cost_per_token": 0.0000000028,
            "reasoning_output_cost_per_token": 0.00000028,
        },
        "xiaomi/mimo-v2.6-pro-ultraspeed": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000435,
            "output_cost_per_token": 0.0000087,
            "cache_read_input_cost_per_token": 0.000000036,
            "reasoning_output_cost_per_token": 0.0000087,
        },
        "inception/mercury-2.5": {
            "context_window_tokens": 260_000,
            "max_output_tokens": 65_536,
            "supports_vision": False,
            "supports_reasoning": True,
            # OpenRouter's current promotional rates, reviewed 2026-09-22.
            "input_cost_per_token": 0.00000004,
            "output_cost_per_token": 0.00000015,
            "cache_read_input_cost_per_token": 0.000000004,
            "reasoning_output_cost_per_token": 0.00000015,
        },
        "x-ai/grok-4.6": {
            "context_window_tokens": 500_000,
            "max_output_tokens": 450_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.000006,
            "cache_read_input_cost_per_token": 0.0000005,
            "reasoning_output_cost_per_token": 0.000006,
        },
        "z-ai/glm-5.3": {
            "context_window_tokens": 1_310_720,
            "input_cost_per_token": 0.0000014,
            "output_cost_per_token": 0.0000044,
            "cache_read_input_cost_per_token": 0.00000026,
            "reasoning_output_cost_per_token": 0.0000044,
        },
        "z-ai/glm-5.3-flash": {
            "context_window_tokens": 1_310_720,
            "input_cost_per_token": 0.000000075,
            "output_cost_per_token": 0.00000025,
            "cache_read_input_cost_per_token": 0.000000015,
            "reasoning_output_cost_per_token": 0.00000025,
        },
        "moonshotai/kimi-k3": {
            "input_cost_per_token": 0.000003,
            "output_cost_per_token": 0.000015,
            "cache_read_input_cost_per_token": 0.0000003,
            "reasoning_output_cost_per_token": 0.000015,
        },
        "qwen/qwen3.8-max": {
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.000006,
            "cache_read_input_cost_per_token": 0.00000025,
            "cache_creation_input_cost_per_token": 0.0000025,
            "reasoning_output_cost_per_token": 0.000006,
        },
        "qwen/qwen3.8-flash": {
            "input_cost_per_token": 0.00000015,
            "output_cost_per_token": 0.00000047,
            "cache_read_input_cost_per_token": 0.000000016,
            "cache_creation_input_cost_per_token": 0.0000002,
            "reasoning_output_cost_per_token": 0.00000047,
        },
        "deepseek/deepseek-v4-pro-0813": {
            "context_window_tokens": 1_048_576,
            "input_cost_per_token": 0.00000066,
            "output_cost_per_token": 0.00000198,
            "cache_read_input_cost_per_token": 0.000000022,
            "reasoning_output_cost_per_token": 0.00000198,
        },
        "deepseek/deepseek-v4-flash-0731": {
            # OpenRouter's public model catalog advertises a 1.31M routing
            # window for this snapshot even though its current top provider is
            # capped at 1,048,576 tokens. Preserve the gateway-level contract;
            # route-specific limits remain OpenRouter's responsibility.
            "context_window_tokens": 1_310_720,
            "input_cost_per_token": 0.000000065,
            "output_cost_per_token": 0.00000018,
            "cache_read_input_cost_per_token": 0.000000016,
            "reasoning_output_cost_per_token": 0.00000018,
        },
        "deepseek/deepseek-v4-flash-vision-exp": {
            "context_window_tokens": 1_048_576,
            "input_cost_per_token": 0.00000022,
            "output_cost_per_token": 0.00000066,
            "cache_read_input_cost_per_token": 0.000000007,
            "reasoning_output_cost_per_token": 0.00000066,
        },
    },
    "together": {
        # Together release pages, 2026-10-30. Retain conservative hosted
        # output caps and provider prices rather than inheriting native limits.
        "MiniMaxAI/MiniMax-M3.1-Flash": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 16_384,
            "input_cost_per_token": 0.00000015,
            "cache_read_input_cost_per_token": 0.000000015,
            "output_cost_per_token": 0.0000006,
        },
        "reflection/Beam-1.0-501B-A23B": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 16_384,
            "openai_compat_requires_initial_instructions": True,
            "openai_compat_requires_assistant_reasoning": True,
            "input_cost_per_token": 0.0000004,
            "cache_read_input_cost_per_token": 0.00000004,
            "output_cost_per_token": 0.0000012,
        },
        "nvidia/NVIDIA-Nemotron-3.5-Super-VL": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 16_384,
            "input_cost_per_token": 0.00000015,
            "cache_read_input_cost_per_token": 0.00000002,
            "output_cost_per_token": 0.0000005,
        },
        # docs.together.ai/docs/serverless-models, 2026-11-24.
        "moonshotai/Kimi-K3.1-Pro": {
            "context_window_tokens": 1_048_576,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "reasoning_output_cost_per_token": 0.00001,
        },
        "Qwen/Qwen4-Max": {
            "context_window_tokens": 1_000_000,
            "input_cost_per_token": 0.000001425,
            "output_cost_per_token": 0.000004275,
            "reasoning_output_cost_per_token": 0.000004275,
        },
        "deepseek-ai/DeepSeek-V4.1-Flash-1017": {
            "context_window_tokens": 1_000_000,
            "input_cost_per_token": 0.0000003,
            "output_cost_per_token": 0.0000012,
            "reasoning_output_cost_per_token": 0.0000012,
        },
        # docs.together.ai/docs/serverless-models, 2026-09-02.
        "zai-org/GLM-5.3": {
            "input_cost_per_token": 0.0000014,
            "output_cost_per_token": 0.0000044,
            "cache_read_input_cost_per_token": 0.00000026,
            "reasoning_output_cost_per_token": 0.0000044,
        },
        "zai-org/GLM-5.3-Flash": {
            # Together lists the text route only; image input is not advertised.
            "supports_vision": False,
            "input_cost_per_token": 0.00000015,
            "output_cost_per_token": 0.0000005,
            "cache_read_input_cost_per_token": 0.00000003,
            "reasoning_output_cost_per_token": 0.0000005,
        },
        "moonshotai/Kimi-K3": {
            "input_cost_per_token": 0.000003,
            "output_cost_per_token": 0.000015,
            "cache_read_input_cost_per_token": 0.0000003,
            "reasoning_output_cost_per_token": 0.000015,
        },
        "deepseek-ai/DeepSeek-V4-Pro-0813": {
            "context_window_tokens": 1_048_576,
            "input_cost_per_token": 0.00000132,
            "output_cost_per_token": 0.00000396,
            "cache_read_input_cost_per_token": 0.00000013,
            "reasoning_output_cost_per_token": 0.00000396,
        },
        "deepseek-ai/DeepSeek-V4-Flash-0731": {
            "input_cost_per_token": 0.00000014,
            "output_cost_per_token": 0.00000028,
            "cache_read_input_cost_per_token": 0.00000003,
            "reasoning_output_cost_per_token": 0.00000028,
        },
        "Qwen/Qwen3.5-9B": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 32_768,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000017,
            "output_cost_per_token": 0.00000025,
            "reasoning_output_cost_per_token": 0.00000025,
        },
        "MiniMaxAI/MiniMax-M3": {
            "context_window_tokens": 524_288,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000003,
            "output_cost_per_token": 0.0000012,
            "cache_read_input_cost_per_token": 0.00000006,
            "reasoning_output_cost_per_token": 0.0000012,
        },
    },
    "fireworks": {
        # docs.fireworks.ai/serverless/pricing, 2026-09-02. Fireworks lists
        # 1,040,000 for its 1M-class routes; canonical capacity is inherited
        # and only the stricter gateway figures are overridden here.
        "accounts/fireworks/models/glm-5p3": {
            "input_cost_per_token": 0.0000014,
            "output_cost_per_token": 0.0000044,
            "cache_read_input_cost_per_token": 0.00000026,
            "reasoning_output_cost_per_token": 0.0000044,
        },
        "accounts/fireworks/models/glm-5p3-flash": {
            "input_cost_per_token": 0.00000015,
            "output_cost_per_token": 0.0000005,
            "cache_read_input_cost_per_token": 0.00000003,
            "reasoning_output_cost_per_token": 0.0000005,
        },
        "accounts/fireworks/models/kimi-k3": {
            "input_cost_per_token": 0.000003,
            "output_cost_per_token": 0.000015,
            "cache_read_input_cost_per_token": 0.0000003,
            "reasoning_output_cost_per_token": 0.000015,
        },
        "accounts/fireworks/models/deepseek-v4-pro-0813": {
            "context_window_tokens": 1_048_576,
            "input_cost_per_token": 0.00000132,
            "output_cost_per_token": 0.00000396,
            "cache_read_input_cost_per_token": 0.000000044,
            "reasoning_output_cost_per_token": 0.00000396,
        },
        "accounts/fireworks/models/deepseek-v4-flash-0731": {
            "context_window_tokens": 1_048_576,
            "input_cost_per_token": 0.00000022,
            "output_cost_per_token": 0.00000066,
            "cache_read_input_cost_per_token": 0.000000007,
            "reasoning_output_cost_per_token": 0.00000066,
        },
        "accounts/fireworks/models/deepseek-v4-flash-vision-exp": {
            "input_cost_per_token": 0.00000022,
            "output_cost_per_token": 0.00000066,
            "cache_read_input_cost_per_token": 0.000000007,
            "reasoning_output_cost_per_token": 0.00000066,
        },
    },
    "nvidia": {
        # NVIDIA's hosted NIM catalog publishes the Nemotron 3 Super, Ultra and
        # 3.5 Lightning models with 1M context; Nano's hosted endpoint
        # advertises 262K. The hosted Nemotron endpoints accept up to 32,768
        # output tokens; 16,384 is their default, not their ceiling. Hosted
        # third-party routes (DeepSeek V4, Kimi K3) use the samples' 16,384
        # ceiling. Free Endpoint access is rate-limited prototyping, so no
        # durable token price is encoded here. The undated DeepSeek ids and
        # Nano are Deprecated free endpoints kept for saved configs.
        "nvidia/nemotron-3-super-120b-a12b": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 32_768,
            "supports_vision": False,
            "supports_reasoning": True,
        },
        "nvidia/nemotron-3-ultra-550b-a55b": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 32_768,
            "supports_vision": False,
            "supports_reasoning": True,
        },
        "nvidia/nemotron-3.5-lightning-30b-a3b": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 16_384,
            "supports_vision": False,
            "supports_reasoning": True,
        },
        "nvidia/nemotron-3-nano-30b-a3b": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 32_768,
            "supports_vision": False,
            "supports_reasoning": True,
        },
        "moonshotai/kimi-k3": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 16_384,
        },
        "deepseek-ai/deepseek-v4-pro-0813": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 16_384,
        },
        "deepseek-ai/deepseek-v4-flash-0731": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 16_384,
        },
        "deepseek-ai/deepseek-v4-pro": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 16_384,
        },
        "deepseek-ai/deepseek-v4-flash": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 16_384,
        },
    },
    "minimax": {
        "MiniMax-M3.1-Flash": {
            "context_window_tokens": 1_000_000,
            "supports_vision": True,
            "supports_reasoning": True,
        },
        # platform.minimax.io/docs/guides/pricing-paygo (2026-09-02). M3 is
        # listed at "permanent 50% off" ($0.30/$1.20); input above 512K bills
        # 2x, which this flat schema cannot express — base rates recorded.
        "MiniMax-M3": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 524_288,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000003,
            "output_cost_per_token": 0.0000012,
            "cache_read_input_cost_per_token": 0.00000006,
            "reasoning_output_cost_per_token": 0.0000012,
        },
        "MiniMax-M2.7": {
            "context_window_tokens": 204_800,
            "max_output_tokens": 204_800,
            "supports_vision": False,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000003,
            "output_cost_per_token": 0.0000012,
            "cache_read_input_cost_per_token": 0.00000006,
            "cache_creation_input_cost_per_token": 0.000000375,
            "reasoning_output_cost_per_token": 0.0000012,
        },
        "MiniMax-M2.7-highspeed": {
            "context_window_tokens": 204_800,
            "max_output_tokens": 204_800,
            "supports_vision": False,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000006,
            "output_cost_per_token": 0.0000024,
            "cache_read_input_cost_per_token": 0.00000006,
            "cache_creation_input_cost_per_token": 0.000000375,
            "reasoning_output_cost_per_token": 0.0000024,
        },
    },
    "bytedance": {
        # Ark (ark.cn-beijing) bills in CNY, so only capacity is recorded. The
        # 2.0 family has a 256K window but a 224K max input; 2.1 and the
        # rolling seed-evolving id allow 256K output.
        "doubao-seed-evolving": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 262_144,
            "supports_vision": True,
            "supports_reasoning": True,
        },
        "doubao-seed-2-1-pro-260628": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 262_144,
            "supports_vision": True,
            "supports_reasoning": True,
        },
        "doubao-seed-2-1-turbo-260628": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 262_144,
            "supports_vision": True,
            "supports_reasoning": True,
        },
        "doubao-seed-2-0-mini-260428": {
            "context_window_tokens": 229_376,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
        },
    },
    "groq": {
        # console.groq.com/docs/model/qwen/qwen3.8-27b prints "131,042" for the
        # window (almost certainly 131,072); the lower literal is kept.
        "qwen/qwen3.8-27b": {
            "context_window_tokens": 131_042,
            "max_output_tokens": 16_384,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000008,
            "output_cost_per_token": 0.000004,
            "reasoning_output_cost_per_token": 0.000004,
        },
        # Compound systems run server-side tools; Groq lists no token price
        # ("-") and an 8,192-token completion cap. Absent from the snapshot.
        "groq/compound": {
            "context_window_tokens": 131_072,
            "max_output_tokens": 8_192,
            "supports_vision": False,
            "supports_reasoning": False,
        },
        "groq/compound-mini": {
            "context_window_tokens": 131_072,
            "max_output_tokens": 8_192,
            "supports_vision": False,
            "supports_reasoning": False,
        },
    },
    "cerebras": {
        # inference-docs.cerebras.ai/models/overview (2026-11-24): 64K context
        # on the free tier, 128K paid. The free-tier window is recorded so no
        # account overflows it; the output ceiling and image input are not
        # published, so a conservative reserve and text-only input are used.
        "qwen-3.8-27b": {
            "context_window_tokens": 65_536,
            "max_output_tokens": 16_384,
            "supports_vision": False,
        },
        # inference-docs.cerebras.ai/models/gemma-4-31b: 65K context / 32K
        # output on the free tier (131K / 40K paid); the page's own price
        # figures contradict each other, so cost stays unknown.
        "gemma-4-31b": {
            "context_window_tokens": 65_536,
            "max_output_tokens": 32_768,
            "supports_vision": True,
            "supports_reasoning": True,
        },
    },
    "mistral": {
        # Official model card (2026-10-30): 1M context and multimodal input.
        # The output ceiling is unpublished; reserve a conservative 32K.
        "mistral-large-4": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 32_768,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000007,
            "cache_read_input_cost_per_token": 0.00000007,
            "output_cost_per_token": 0.0000021,
            "reasoning_output_cost_per_token": 0.0000021,
        },
        # docs.mistral.ai/models/mistral-small-4-0-26-03: 256K context; the
        # output ceiling is unpublished, so a conservative reserve is used.
        "mistral-small-2603": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 32_768,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000015,
            "output_cost_per_token": 0.0000006,
            "reasoning_output_cost_per_token": 0.0000006,
        },
        # GLM 5.3 Flash on Mistral (changelog 2026-10-22): 1M context,
        # multimodal, $0.15 in / $0.03 cached / $0.50 out. Capacity comes
        # from the canonical GLM-5.3-Flash record.
        "zai-glm-5-3-flash": {
            "input_cost_per_token": 0.00000015,
            "cache_read_input_cost_per_token": 0.00000003,
            "output_cost_per_token": 0.0000005,
        },
        # GLM-5.3 joined Mistral's Public Preview on 2026-09-15. Its page
        # documents tools and text input, but no reasoning control.
        "zai-glm-5-3": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": False,
            "input_cost_per_token": 0.0000014,
            "output_cost_per_token": 0.0000044,
            "cache_read_input_cost_per_token": 0.00000014,
        },
        # Third-party GLM-5.2 route hosted by Mistral (Public Preview,
        # 2026-08-06). Reasoning support is not documented on the page.
        "zai-glm-5-2": {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": False,
            "input_cost_per_token": 0.0000014,
            "output_cost_per_token": 0.0000044,
            "cache_read_input_cost_per_token": 0.00000014,
        },
    },
    "cohere": {
        # docs.cohere.com/docs/models (2026-09-02). Per-token prices for the
        # live Command models render client-side and could not be verified,
        # so only capacity is recorded. The preset default was falling back
        # to 128K/8K.
        "command-a-plus-05-2026": {
            "context_window_tokens": 128_000,
            "max_output_tokens": 64_000,
            "supports_vision": True,
            "supports_reasoning": True,
        },
        "command-a-reasoning-08-2025": {
            "context_window_tokens": 256_000,
            "max_output_tokens": 32_000,
            "supports_vision": False,
            "supports_reasoning": True,
        },
    },
    "perplexity": {
        # Agent API (docs.perplexity.ai/docs/agent-api/models, 2026-09-02).
        # Perplexity publishes prices but no windows for its hosted routes;
        # GLM/Kimi/DeepSeek capacity comes from the canonical layer. Sonar's
        # window is undocumented, so a conservative 128K is recorded.
        "perplexity/sonar": {
            "context_window_tokens": 128_000,
            "max_output_tokens": 8_192,
            "supports_vision": False,
            "supports_reasoning": False,
            "input_cost_per_token": 0.00000025,
            "output_cost_per_token": 0.0000025,
        },
        "perplexity/glm-5.3": {
            "input_cost_per_token": 0.0000014,
            "output_cost_per_token": 0.0000044,
            "reasoning_output_cost_per_token": 0.0000044,
        },
        # Agent API model list, 2026-11-24.
        "perplexity/glm-5.3-flash": {
            "input_cost_per_token": 0.00000015,
            "output_cost_per_token": 0.0000005,
            "cache_read_input_cost_per_token": 0.00000003,
            "reasoning_output_cost_per_token": 0.0000005,
        },
        "perplexity/deepseek-v4-pro-0813": {
            "input_cost_per_token": 0.00000132,
            "output_cost_per_token": 0.00000396,
            "cache_read_input_cost_per_token": 0.000000044,
            "reasoning_output_cost_per_token": 0.00000396,
        },
        "perplexity/nemotron-3.5-super-120b-a12b": {
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 131_072,
            "supports_vision": False,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000002,
            "output_cost_per_token": 0.0000005,
            "cache_read_input_cost_per_token": 0.00000004,
            "reasoning_output_cost_per_token": 0.0000005,
        },
        "perplexity/kimi-k3": {
            "input_cost_per_token": 0.000003,
            "output_cost_per_token": 0.000015,
            "reasoning_output_cost_per_token": 0.000015,
        },
        "perplexity/kimi-k2.7-code": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 32_768,
            "supports_vision": False,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000095,
            "output_cost_per_token": 0.000004,
            "reasoning_output_cost_per_token": 0.000004,
        },
        "perplexity/deepseek-v4-flash-0731": {
            "input_cost_per_token": 0.00000013,
            "output_cost_per_token": 0.00000026,
            "reasoning_output_cost_per_token": 0.00000026,
        },
    },
    "moonshot": {
        # platform.kimi.ai pricing pages (USD, global platform). Capacity for
        # kimi-k3 and kimi-k3.1-pro is inherited from the canonical layer.
        # K3.1 Pro $2/$10, Highspeed $4/$20; cache hits $0.20 on both.
        "kimi-k3.1-pro": {
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "cache_read_input_cost_per_token": 0.0000002,
        },
        "kimi-k3.1-pro-highspeed": {
            "input_cost_per_token": 0.000004,
            "output_cost_per_token": 0.00002,
            "cache_read_input_cost_per_token": 0.0000002,
        },
        # Kimi Code ids: membership billing, so no token prices. Moderato/Plus
        # members and above can call them and only Allegretto/Pro and above get
        # the 1M window, so the window every eligible tier has is recorded.
        **{
            model: {
                "context_window_tokens": 262_144,
                "max_output_tokens": 131_072,
                "supports_vision": True,
                "supports_reasoning": True,
            }
            for model in ("k3.1-pro", "k3.1-pro-highspeed")
        },
        "kimi-k3": {
            "input_cost_per_token": 0.000003,
            "output_cost_per_token": 0.000015,
            "cache_read_input_cost_per_token": 0.0000003,
        },
        "kimi-k2.7-code": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 32_768,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000095,
            "output_cost_per_token": 0.000004,
            "cache_read_input_cost_per_token": 0.00000019,
        },
        "kimi-k2.7-code-highspeed": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 32_768,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.0000019,
            "output_cost_per_token": 0.000008,
            "cache_read_input_cost_per_token": 0.00000038,
        },
        "kimi-k2.6": {
            "context_window_tokens": 262_144,
            "max_output_tokens": 32_768,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00000095,
            "output_cost_per_token": 0.000004,
            "cache_read_input_cost_per_token": 0.00000016,
        },
    },
    "anthropic": {
        # Opus 5 and Fable 5.1 ship ahead of the vendored litellm mirror, and
        # that mirror is refresh-policy pinned to an upstream commit — so their
        # capacity lives here rather than as a hand-edit that would falsify the
        # snapshot's provenance. Drop these once a catalog refresh carries them.
        # Anthropic publishes separate input and output capacities. Preserve both.
        # Sonnet 5.6 (2026-12-21): $2/$10, cache reads $0.10 (5% of input),
        # cache writes $2.50 (5 minutes) / $4 (1 hour).
        "claude-sonnet-5-6": {
            "context_window_tokens": 1_128_000,
            "max_input_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "cache_read_input_cost_per_token": 0.0000001,
            "cache_creation_input_cost_per_token": 0.0000025,
            "cache_creation_5m_input_cost_per_token": 0.0000025,
            "cache_creation_1h_input_cost_per_token": 0.000004,
        },
        # Sonnet 5.5 (2026-09-28): $2/$10, cache reads $0.10 (5% of input),
        # cache writes $2.50 (5 minutes) / $4 (1 hour).
        "claude-sonnet-5-5": {
            "context_window_tokens": 1_128_000,
            "max_input_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000002,
            "output_cost_per_token": 0.00001,
            "cache_read_input_cost_per_token": 0.0000001,
            "cache_creation_input_cost_per_token": 0.0000025,
            "cache_creation_5m_input_cost_per_token": 0.0000025,
            "cache_creation_1h_input_cost_per_token": 0.000004,
        },
        # Fable 5.2 (2026-11-09): $8/$40, cache reads $0.20 (2.5% of input),
        # cache writes $10 (5 minutes) / $16 (1 hour).
        "claude-fable-5-2": {
            "context_window_tokens": 1_128_000,
            "max_input_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000008,
            "output_cost_per_token": 0.00004,
            "cache_read_input_cost_per_token": 0.0000002,
            "cache_creation_input_cost_per_token": 0.00001,
            "cache_creation_5m_input_cost_per_token": 0.00001,
            "cache_creation_1h_input_cost_per_token": 0.000016,
        },
        # Opus 5.5 (2026-09-22): $4/$20 per MTok, cache reads $0.20.
        "claude-opus-5-5": {
            "context_window_tokens": 1_128_000,
            "max_input_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000004,
            "output_cost_per_token": 0.00002,
            "cache_read_input_cost_per_token": 0.0000002,
            "cache_creation_input_cost_per_token": 0.000005,
            "cache_creation_5m_input_cost_per_token": 0.000005,
            "cache_creation_1h_input_cost_per_token": 0.000008,
        },
        "claude-opus-5": {
            "context_window_tokens": 1_128_000,
            "max_input_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.000005,
            "output_cost_per_token": 0.000025,
            "cache_read_input_cost_per_token": 0.0000005,
            "cache_creation_input_cost_per_token": 0.00000625,
            "cache_creation_5m_input_cost_per_token": 0.00000625,
            "cache_creation_1h_input_cost_per_token": 0.00001,
        },
        # Fable 5.1 (2026-09-01): Fable 5 in/out pricing with cache reads at
        # 0.025x ($0.25/MTok) instead of 0.1x.
        "claude-fable-5-1": {
            "context_window_tokens": 1_128_000,
            "max_input_tokens": 1_000_000,
            "max_output_tokens": 128_000,
            "supports_vision": True,
            "supports_reasoning": True,
            "input_cost_per_token": 0.00001,
            "output_cost_per_token": 0.00005,
            "cache_read_input_cost_per_token": 0.00000025,
            "cache_creation_input_cost_per_token": 0.0000125,
            "cache_creation_5m_input_cost_per_token": 0.0000125,
            "cache_creation_1h_input_cost_per_token": 0.00002,
        },
    },
}
# Hosted Flash has the same capabilities and token prices as the direct API.
# Keep legacy IDs resolvable for sessions restored before config migration.
# Hosted input bounds are gateway admission units, separate from model context.
_HOSTED_FLASH_IDS = (
    "deepseek-flash",
    "deepseek-v4-flash",
    "deepseek-v4-flash-vision-exp",
    "deepseek-v4.1-flash-expires-on-0910",
)
_PROVIDER_CANONICAL_MODEL_IDS["alysis"] = {model: "deepseek-flash" for model in _HOSTED_FLASH_IDS}
_OFFICIAL_PROVIDER_MODEL_SOURCES["alysis"] = {
    model: _OFFICIAL_PROVIDER_MODEL_SOURCES["deepseek"]["deepseek-flash"]
    for model in _HOSTED_FLASH_IDS
}
_OFFICIAL_PROVIDER_MODEL_METADATA["alysis"] = {
    model: {
        **_OFFICIAL_PROVIDER_MODEL_METADATA["deepseek"]["deepseek-flash"],
        "openai_compat_transport": "deepseek",
        "openai_compat_hosted_input_bound_limit": 1_048_576,
        "openai_compat_hosted_admission_model": "deepseek-flash",
    }
    for model in _HOSTED_FLASH_IDS
}
_PROVIDER_CANONICAL_MODEL_IDS["alysis"]["glm-5.3-flash"] = "glm-5.3-flash"
_OFFICIAL_PROVIDER_MODEL_SOURCES["alysis"]["glm-5.3-flash"] = (
    "https://docs.z.ai/guides/vlm/glm-5.3-flash",
    "https://docs.z.ai/guides/overview/pricing",
)
_OFFICIAL_PROVIDER_MODEL_METADATA["alysis"]["glm-5.3-flash"] = {
    "context_window_tokens": 1_000_000,
    "max_output_tokens": 131_072,
    "openai_compat_hosted_input_bound_limit": 1_000_000,
    "openai_compat_hosted_preserved_thinking_envelope": True,
    # Hosted vision needs a documented conservative image-token bound before
    # it can use credit reservations; text and function tools are enabled now.
    "supports_vision": False,
    "supports_reasoning": True,
    "input_cost_per_token": 0.00000015,
    "cache_read_input_cost_per_token": 0.00000003,
    "output_cost_per_token": 0.0000005,
}

# Reviewed hosted gateway capacities and rate-card metadata; membership remains account-gated.
for _hosted_id, _sources, _meta in (
    (
        "minimax-m3.1-flash",
        ("https://www.together.ai/models/minimax-m3-1-flash",),
        {
            "context_window_tokens": 1000000,
            "max_output_tokens": 524_288,
            "openai_compat_legacy_max_output_tokens": 16_384,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "input_cost_per_token": 1.5e-7,
            "cache_read_input_cost_per_token": 1.5e-8,
            "output_cost_per_token": 6e-7,
        },
    ),
    (
        "qwen3.8-flash",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "context_window_tokens": 1000000,
            "max_output_tokens": 16384,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "input_cost_per_token": 1.5e-7,
            "cache_read_input_cost_per_token": 1.5e-7,
            "output_cost_per_token": 4.6999999999999995e-7,
        },
    ),
    (
        "gpt-oss-120b",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "context_window_tokens": 131072,
            "max_output_tokens": 16384,
            "openai_compat_hosted_input_bound_limit": 131_072,
            "input_cost_per_token": 1.5e-7,
            "cache_read_input_cost_per_token": 1.5e-7,
            "output_cost_per_token": 6e-7,
        },
    ),
    (
        "reflection-beam",
        ("https://www.together.ai/models/reflection-beam",),
        {
            "context_window_tokens": 1000000,
            "max_output_tokens": 131_072,
            "openai_compat_legacy_max_output_tokens": 16_384,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "openai_compat_requires_initial_instructions": True,
            "openai_compat_requires_assistant_reasoning": True,
            "input_cost_per_token": 4.0000000000000003e-7,
            "cache_read_input_cost_per_token": 4e-8,
            "output_cost_per_token": 0.0000012,
        },
    ),
    (
        "nemotron-3.5-super-vl",
        ("https://www.together.ai/models/nemotron-3-5-super-vl",),
        {
            "context_window_tokens": 262144,
            "max_output_tokens": 131_072,
            "openai_compat_legacy_max_output_tokens": 16_384,
            "openai_compat_hosted_input_bound_limit": 262_144,
            "openai_compat_prefers_deferred_tool_schemas": True,
            "input_cost_per_token": 1.5e-7,
            "cache_read_input_cost_per_token": 2e-8,
            "output_cost_per_token": 5e-7,
        },
    ),
    (
        "mistral-small-4",
        ("https://docs.mistral.ai/models/mistral-small-4-0-26-03",),
        {
            "context_window_tokens": 256000,
            "max_output_tokens": 16384,
            "openai_compat_hosted_input_bound_limit": 256_000,
            "input_cost_per_token": 1.5e-7,
            "cache_read_input_cost_per_token": 1.5e-8,
            "output_cost_per_token": 6e-7,
        },
    ),
    (
        "glm-5.3",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "context_window_tokens": 1000000,
            "max_output_tokens": 131_072,
            "openai_compat_legacy_max_output_tokens": 16_384,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "input_cost_per_token": 0.0000014,
            "cache_read_input_cost_per_token": 2.6e-7,
            "output_cost_per_token": 0.0000044,
        },
    ),
    (
        "qwen3.8-2.4t",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "context_window_tokens": 1000000,
            "max_output_tokens": 16384,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "openai_compat_requires_initial_instructions": True,
            "input_cost_per_token": 0.000002,
            "cache_read_input_cost_per_token": 2.5e-7,
            "output_cost_per_token": 0.000006,
        },
    ),
    (
        "kimi-k3",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "context_window_tokens": 1000000,
            "max_output_tokens": 131_072,
            "openai_compat_legacy_max_output_tokens": 16_384,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "input_cost_per_token": 0.000003,
            "cache_read_input_cost_per_token": 3e-7,
            "output_cost_per_token": 0.000015,
        },
    ),
    (
        "kimi-k3.1-pro",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "context_window_tokens": 1000000,
            "max_output_tokens": 131_072,
            "openai_compat_legacy_max_output_tokens": 16_384,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "input_cost_per_token": 0.000002,
            "cache_read_input_cost_per_token": 0.0000002,
            "output_cost_per_token": 0.00001,
        },
    ),
    *(
        (
            model,
            _OFFICIAL_PROVIDER_MODEL_SOURCES["gemini"][model],
            {
                # Keep Google's thought signatures. The plan can further limit output.
                "openai_compat_transport": "gemini",
                "context_window_tokens": 1_000_000,
                "max_output_tokens": _CANONICAL_MODEL_METADATA[model]["max_output_tokens"],
                "supports_long_decode": _OFFICIAL_PROVIDER_MODEL_METADATA["gemini"][model].get(
                    "supports_long_decode", False
                ),
                "openai_compat_nonstream_max_output_tokens": nonstream,
                "openai_compat_legacy_max_output_tokens": legacy,
                "openai_compat_hosted_input_bound_limit": 1_000_000,
            },
        )
        for model, legacy, nonstream in (
            ("gemini-4-carbon", 16_384, 32_768),
            ("gemini-4-hydrogen", None, 65_536),
            ("gemini-4-neon", None, 65_536),
        )
    ),
    (
        "muse-spark-open",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "context_window_tokens": 1000000,
            "max_output_tokens": 16384,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "input_cost_per_token": 0.00000125,
            "cache_read_input_cost_per_token": 1.5e-7,
            "output_cost_per_token": 0.00000425,
        },
    ),
    (
        "deepseek-v4.1-flash",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "openai_compat_transport": "deepseek",
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 393_216,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "input_cost_per_token": 0.0000003,
            "cache_read_input_cost_per_token": 0.000000006,
            "output_cost_per_token": 0.0000012,
        },
    ),
    (
        "deepseek-v4-pro",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "openai_compat_transport": "deepseek",
            "context_window_tokens": 1_048_576,
            "max_output_tokens": 384_000,
            "openai_compat_hosted_input_bound_limit": 1_048_576,
            "input_cost_per_token": 0.00000132,
            "cache_read_input_cost_per_token": 0.00000013,
            "output_cost_per_token": 0.00000396,
        },
    ),
    (
        "minimax-m3",
        ("https://docs.together.ai/docs/serverless/models",),
        {
            "context_window_tokens": 524_288,
            "max_output_tokens": 131_072,
            "openai_compat_hosted_input_bound_limit": 524_288,
            "input_cost_per_token": 0.0000003,
            "cache_read_input_cost_per_token": 0.00000006,
            "output_cost_per_token": 0.0000012,
        },
    ),
    (
        "mistral-large-4",
        (
            "https://docs.mistral.ai/models/mistral-large-4",
            "https://docs.mistral.ai/inference/pricing",
        ),
        {
            "context_window_tokens": 1_000_000,
            "max_output_tokens": 131_072,
            "openai_compat_hosted_input_bound_limit": 1_000_000,
            "input_cost_per_token": 0.00000136,
            "cache_read_input_cost_per_token": 0.00000014,
            "output_cost_per_token": 0.00000418,
        },
    ),
):
    _PROVIDER_CANONICAL_MODEL_IDS["alysis"][_hosted_id] = _hosted_id
    _OFFICIAL_PROVIDER_MODEL_SOURCES["alysis"][_hosted_id] = _sources
    _OFFICIAL_PROVIDER_MODEL_METADATA["alysis"][_hosted_id] = {
        **_meta,
        "supports_vision": False,
        "supports_reasoning": True,
    }

_PROVIDER_CANONICAL_MODEL_IDS["alysis"]["gpt-6-luna"] = "gpt-6-luna"
_OFFICIAL_PROVIDER_MODEL_SOURCES["alysis"]["gpt-6-luna"] = (
    "https://developers.openai.com/api/docs/models/gpt-6-luna",
    "https://developers.openai.com/api/docs/pricing",
)
_OFFICIAL_PROVIDER_MODEL_METADATA["alysis"]["gpt-6-luna"] = {
    "context_window_tokens": 1_050_000,
    "max_output_tokens": 128_000,
    "supports_vision": True,
    "supports_reasoning": True,
    "input_cost_per_token": 0.0000001,
    "cache_read_input_cost_per_token": 0.00000001,
    "cache_creation_input_cost_per_token": 0.000000125,
    "output_cost_per_token": 0.0000005,
}

# Hosted Terra uses provider-native image counting and actual-usage settlement.
# https://developers.openai.com/api/docs/models/gpt-6.1-terra (2026-10-30).
_PROVIDER_CANONICAL_MODEL_IDS["alysis"]["gpt-6.1-terra"] = "gpt-6.1-terra"
_OFFICIAL_PROVIDER_MODEL_SOURCES["alysis"]["gpt-6.1-terra"] = (
    "https://developers.openai.com/api/docs/models/gpt-6.1-terra",
)
_OFFICIAL_PROVIDER_MODEL_METADATA["alysis"]["gpt-6.1-terra"] = {
    "context_window_tokens": 1_050_000,
    "max_output_tokens": 128_000,
    "supports_vision": True,
    "supports_reasoning": True,
    "input_cost_per_token": 0.000001,
    "cache_read_input_cost_per_token": 0.00000005,
    "cache_creation_input_cost_per_token": 0.00000125,
    "output_cost_per_token": 0.000005,
}

# Keep each Sol version distinct. Account catalogs control which versions can run.
_HOSTED_SOL_MODELS = ("gpt-6.1-sol", "gpt-6.2-sol")
for _sol in _HOSTED_SOL_MODELS:
    _PROVIDER_CANONICAL_MODEL_IDS["alysis"][_sol] = _sol
    _OFFICIAL_PROVIDER_MODEL_SOURCES["alysis"][_sol] = _OFFICIAL_PROVIDER_MODEL_SOURCES["openai"][
        _sol
    ]
    _OFFICIAL_PROVIDER_MODEL_METADATA["alysis"][_sol] = dict(
        _OFFICIAL_PROVIDER_MODEL_METADATA["openai"][_sol]
    )

# Anthropic's launch specifications and standard five-minute cache pricing.
_PROVIDER_CANONICAL_MODEL_IDS["alysis"]["claude-sonnet-5-5"] = "claude-sonnet-5-5"
_OFFICIAL_PROVIDER_MODEL_SOURCES["alysis"]["claude-sonnet-5-5"] = (
    "https://platform.claude.com/docs/en/models/sonnet-5-5/overview",
)
_OFFICIAL_PROVIDER_MODEL_METADATA["alysis"]["claude-sonnet-5-5"] = {
    "context_window_tokens": 1_000_000,
    "max_output_tokens": 128_000,
    "supports_vision": True,
    "supports_reasoning": True,
    "input_cost_per_token": 0.000002,
    "cache_read_input_cost_per_token": 0.0000002,
    "cache_creation_input_cost_per_token": 0.0000025,
    "output_cost_per_token": 0.00001,
}

# Verified launch specifications, 2026-10-07. Flat metadata shows the <=100K
# prompt tier; hosted settlement applies 5x to ALL tokens above that threshold.
for _haiku_provider in ("anthropic", "alysis"):
    _PROVIDER_CANONICAL_MODEL_IDS.setdefault(_haiku_provider, {})["claude-haiku-5-5"] = (
        "claude-haiku-5-5"
    )
    _OFFICIAL_PROVIDER_MODEL_SOURCES.setdefault(_haiku_provider, {})["claude-haiku-5-5"] = (
        "https://platform.claude.com/docs/en/models/haiku-5-5/overview",
    )
    _OFFICIAL_PROVIDER_MODEL_METADATA.setdefault(_haiku_provider, {})["claude-haiku-5-5"] = {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 128_000,
        "supports_vision": True,
        "supports_reasoning": True,
        "input_cost_per_token": 0.0000001,
        "cache_read_input_cost_per_token": 0.00000001,
        "cache_creation_input_cost_per_token": 0.000000125,
        "output_cost_per_token": 0.0000005,
    }

_HOSTED_NATIVE_IMAGE_MODELS = frozenset(
    {
        "gpt-6-luna",
        *_HOSTED_SOL_MODELS,
        "gpt-6.1-terra",
        "claude-haiku-5-5",
        "claude-sonnet-5-5",
        "deepseek-flash",
        "deepseek-v4.1-flash",
        "glm-5.3-flash",
        "minimax-m3.1-flash",
        "kimi-k3",
        "mistral-large-4",
    }
)
_HOSTED_ASSISTED_IMAGE_MODELS = frozenset(
    {"reflection-beam", "glm-5.3", "deepseek-v4-pro", "nemotron-3.5-super-vl"}
)
# This is hosted input support, not a claim about a text-only model's native vision.
# The gateway describes assisted images with Luna before the selected model answers.
for _image_model in _HOSTED_NATIVE_IMAGE_MODELS | _HOSTED_ASSISTED_IMAGE_MODELS:
    if _image_model in _OFFICIAL_PROVIDER_MODEL_METADATA["alysis"]:
        _OFFICIAL_PROVIDER_MODEL_METADATA["alysis"][_image_model]["supports_vision"] = True

# The Alysis gateway refuses a request that carries more than 128 tools, on every route it serves
# (chat completions, responses and messages), whichever model it routes to.
ALYSIS_GATEWAY_TOOL_LIMIT = 128
# It also refuses a request whose images, those of earlier messages included, pass these limits
# (HOSTED_IMAGE_LIMITS in the gateway).
ALYSIS_GATEWAY_IMAGE_LIMIT = 10
ALYSIS_GATEWAY_IMAGE_BYTES = 4 * 1024 * 1024
for _hosted_meta in _OFFICIAL_PROVIDER_MODEL_METADATA["alysis"].values():
    _hosted_meta["max_tool_count"] = ALYSIS_GATEWAY_TOOL_LIMIT
    _hosted_meta["max_image_count"] = ALYSIS_GATEWAY_IMAGE_LIMIT
    _hosted_meta["max_image_bytes"] = ALYSIS_GATEWAY_IMAGE_BYTES

_BUILT_IN_MODEL_METADATA: dict[str, dict[str, Any]] = {
    "deepseek-chat": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 384_000,
        "supports_vision": False,
        "input_cost_per_token": 0.000000435,
        "output_cost_per_token": 0.00000087,
    },
    "deepseek-reasoner": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 384_000,
        "supports_vision": False,
        "input_cost_per_token": 0.000000435,
        "output_cost_per_token": 0.00000087,
    },
    # Xiaomi MiMo V2.6 launch (2026-09-22), overseas USD pay-as-you-go rates.
    # https://mimo.mi.com/docs/en-US/quick-start/summary/model
    # https://mimo.mi.com/docs/en-US/api/chat/openai-api
    # https://mimo.mi.com/docs/en-US/price/pay-as-you-go
    "mimo-v2.6-pro": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
        "input_cost_per_token": 0.000000435,
        "output_cost_per_token": 0.00000087,
        "cache_read_input_cost_per_token": 0.0000000036,
    },
    "mimo-v2.6-flash": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
        "input_cost_per_token": 0.00000014,
        "output_cost_per_token": 0.00000028,
        "cache_read_input_cost_per_token": 0.0000000028,
    },
    "mimo-v2.6-pro-ultraspeed": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
        "input_cost_per_token": 0.00000435,
        "output_cost_per_token": 0.0000087,
        "cache_read_input_cost_per_token": 0.000000036,
    },
    # Xiaomi MiMo pay-as-you-go ids (mimo.mi.com/docs/en-US/price/pay-as-you-go,
    # 2026-09-02). mimo-v2-flash shut down 2026-06-30 and is aliased to
    # mimo-v2.5 at the preset layer. Cache reads are $0.0036 / $0.0028 per MTok.
    "mimo-v2.5-pro": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": False,
        "supports_reasoning": True,
        "input_cost_per_token": 0.000000435,
        "output_cost_per_token": 0.00000087,
        "cache_read_input_cost_per_token": 0.0000000036,
    },
    "mimo-v2.5": {
        "context_window_tokens": 1_000_000,
        "max_output_tokens": 131_072,
        "supports_vision": True,
        "supports_reasoning": True,
        "input_cost_per_token": 0.00000014,
        "output_cost_per_token": 0.00000028,
        "cache_read_input_cost_per_token": 0.0000000028,
    },
    # Legacy friendly id kept for sessions that logged in before model choice.
    # Hosted Xiaomi MiMo trial: the CLI sends the friendly id "mimo" (the proxy
    # pins it to the real upstream id server-side). Without an entry here the id
    # resolves nowhere and falls back to generic unknown-model metadata, emitting
    # a metadata note on every run and silently shrinking the usable context.
    # Values mirror the bundled `openrouter/xiaomi/mimo-v2-flash` catalog entry
    # (262144 input / 16384 output); costs use the mimo-v2.5-pro list price.
    "mimo": {
        "context_window_tokens": 262_144,
        "max_output_tokens": 16_384,
        "supports_vision": False,
        "input_cost_per_token": 0.000000435,
        "output_cost_per_token": 0.00000087,
    },
    # Kimi Code membership ids served by api.kimi.com/coding/v1 (subscription
    # billing, so no per-token costs). Context windows from
    # kimi.com/code/docs, September 2026. k3 is 1M only on Allegretto+ (256K on
    # Moderato); k3-256k is the same model pinned to 256K at ~half the quota.
    "k3": {
        "context_window_tokens": 1_048_576,
        "max_output_tokens": 1_048_576,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "k3-256k": {
        "context_window_tokens": 262_144,
        "max_output_tokens": 262_144,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    # K3.1 Pro on Kimi Code (k3.1-pro / k3.1-pro-highspeed): Moderato/Plus
    # members and above can call it, and only Allegretto/Pro and above get
    # the full 1M window, so the window every eligible tier has is recorded.
    # 131,072 is the documented completion allowance.
    **{
        model: {
            "context_window_tokens": 262_144,
            "max_output_tokens": 131_072,
            "supports_vision": True,
            "supports_reasoning": True,
        }
        for model in ("k3.1-pro", "k3.1-pro-highspeed")
    },
    "kimi-for-coding": {
        "context_window_tokens": 262_144,
        "max_output_tokens": 262_144,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    "kimi-for-coding-highspeed": {
        "context_window_tokens": 262_144,
        "max_output_tokens": 262_144,
        "supports_vision": True,
        "supports_reasoning": True,
    },
    # Moonshot Kimi models newer than the bundled LiteLLM snapshot (which tops
    # out at moonshot/kimi-k2.6). Values from platform.kimi.ai/docs/pricing,
    # July 2026; remove once a snapshot refresh covers these ids.
    "kimi-k3": {
        "context_window_tokens": 1_048_576,
        "max_output_tokens": 1_048_576,
        "supports_vision": True,
        "supports_reasoning": True,
        "input_cost_per_token": 0.000003,
        "output_cost_per_token": 0.000015,
        "cache_read_input_cost_per_token": 0.0000003,
    },
    "kimi-k2.7-code": {
        "context_window_tokens": 262_144,
        "max_output_tokens": 262_144,
        "supports_vision": True,
        "supports_reasoning": True,
        "input_cost_per_token": 0.00000095,
        "output_cost_per_token": 0.000004,
        "cache_read_input_cost_per_token": 0.00000019,
    },
    "kimi-k2.7-code-highspeed": {
        "context_window_tokens": 262_144,
        "max_output_tokens": 262_144,
        "supports_vision": True,
        "supports_reasoning": True,
        "input_cost_per_token": 0.0000019,
        "output_cost_per_token": 0.000008,
        "cache_read_input_cost_per_token": 0.00000038,
    },
}


@dataclass(frozen=True)
class ModelMeta:
    model_name: str
    context_window_tokens: int
    max_output_tokens: int
    input_cost_per_token: float | None = None
    output_cost_per_token: float | None = None
    cache_read_input_cost_per_token: float | None = None
    cache_creation_input_cost_per_token: float | None = None
    cache_creation_5m_input_cost_per_token: float | None = None
    cache_creation_1h_input_cost_per_token: float | None = None
    reasoning_output_cost_per_token: float | None = None
    raw_metadata: dict[str, Any] = field(default_factory=dict)
    source: str = "fallback"
    supports_vision: bool = False
    supports_reasoning: bool | None = None
    field_sources: dict[str, str] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    provider_key: str | None = None
    # How many tools the provider takes in one request; None when no source declares it.
    max_tool_count: int | None = None
    # The images it takes in one request, counting the ones of earlier messages.
    max_image_count: int | None = None
    max_image_bytes: int | None = None
    # An input-only limit on the current session, independent of the model's total window.
    max_input_tokens: int | None = None
    plan_output_ceiling: int | None = None
    # Separate provider input allowance when the catalog represents a sum.
    provider_max_input_tokens: int | None = None
    long_decode: bool = False

    @property
    def effective_max_output_tokens(self) -> int:
        limit = self.plan_output_ceiling
        return (
            min(self.max_output_tokens, limit)
            if type(limit) is int and limit > 0
            else self.max_output_tokens
        )

    @property
    def input_counting_margin(self) -> int:
        # The hosted gateway adds headroom to counted Messages and Responses inputs.
        protocol = declared_model_protocol("alysis", self.model_name)
        return 256 if protocol in (ANTHROPIC_MESSAGES_PROTOCOL, OPENAI_RESPONSES_PROTOCOL) else 0


@dataclass
class _LayerData:
    name: str
    values: dict[str, Any] = field(default_factory=dict)
    field_sources: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    raw_metadata: dict[str, Any] = field(default_factory=dict)
    model_name: str | None = None


def _parse_field(field: str, raw_value: Any) -> Any | None:
    if field in _INT_FIELDS:
        return parse_positive_int(raw_value)
    if field in _FLOAT_FIELDS:
        return parse_non_negative_float(raw_value)
    if field in _BOOL_FIELDS:
        return parse_bool(raw_value)
    return None


def _dedupe_warnings(values: list[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()
    for value in values:
        clean = value.strip()
        if not clean:
            continue
        if clean in seen:
            continue
        seen.add(clean)
        deduped.append(clean)
    return deduped


def _build_model_alias_index(mapping: dict[str, Any]) -> dict[str, str]:
    index: dict[str, str] = {}
    for key in mapping:
        if not isinstance(key, str):
            continue
        for variant in model_name_variants(key):
            index.setdefault(variant.casefold(), key)
    return index


def canonical_model_id(model: str, provider_key: str | None = None) -> str | None:
    """Resolve portable model identity using the catalog's existing aliases."""
    mappings = [_PROVIDER_CANONICAL_MODEL_IDS.get(str(provider_key or ""), {})]
    mappings.extend(_PROVIDER_CANONICAL_MODEL_IDS.values())
    for mapping in mappings:
        index = _build_model_alias_index(mapping)
        for variant in model_name_variants(model):
            key = index.get(variant.casefold())
            if key is not None:
                return mapping[key]
    index = _build_model_alias_index(_CANONICAL_MODEL_METADATA)
    return next(
        (index[v.casefold()] for v in model_name_variants(model) if v.casefold() in index),
        None,
    )


def catalog_model_for_provider(model: str, provider_key: str) -> str | None:
    """Find a catalog model on its originating provider, without network access."""
    mapping = _OFFICIAL_PROVIDER_MODEL_METADATA.get(provider_key, {})
    index = _build_model_alias_index(mapping)
    for candidate in (canonical_model_id(model) or model, model):
        for variant in model_name_variants(candidate):
            key = index.get(variant.casefold())
            if key is not None:
                return key
    return None


def paid_output_ceiling(model: str, plan: int | None, route: int | None) -> int | None:
    """The live account is authoritative. Older snapshots predate per-route limits.

    The legacy gateway rejected oversized requests *before* checking the plan.
    Use its declared route metadata only until a grant arrives for this model.
    Never apply paid transport restrictions to an independent provider.
    """
    if type(plan) is not int or plan <= 0:
        # Keep explicit route grants, but don't infer legacy restrictions without a plan.
        return route if type(route) is int and route > 0 else None
    if route is None:
        previous = catalog_openai_compat_option(model, "alysis", "legacy_max_output_tokens")
        route = previous if type(previous) is int else None
    return min(plan, route) if type(route) is int and route > 0 else plan


def catalog_openai_compat_option(
    model: str | None, provider_key: str | None, option: str, *, allow_aliases: bool = True
) -> str | bool | int | None:
    """Read a Chat Completions option from the serving catalog, including saved aliases."""
    name = model or ""
    if allow_aliases:
        name = name.strip()
    models = _OFFICIAL_PROVIDER_MODEL_METADATA.get(provider_key or "", {})
    if not name or not models:
        return None
    record = models.get(name)
    if record is None and allow_aliases:
        model_id = catalog_model_for_provider(name, provider_key or "")
        record = models.get(model_id or "")
    value = record.get(f"openai_compat_{option}") if record is not None else None
    return value if isinstance(value, (str, bool, int)) else None


# The protocol a provider's route serves a model on, where that differs from the route's own.
# Models whose function tools need OpenAI's Responses route while they reason: their Chat
# Completions surface accepts tools only at effort none (GPT-6.1 Terra) or documents tool calling
# on Responses only (GPT-6.1 Sol, and GPT-6.2, which also rejects effort none). And the Alysis
# gateway's Claude models, which it serves for reasoning and tools on Anthropic's Messages route
# only. Declared per serving provider, like the other per-model capabilities in this catalog.
_MODEL_ROUTE_PROTOCOLS: dict[str, dict[str, str]] = {
    "openai": dict.fromkeys(
        ("gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6.1-terra"),
        OPENAI_RESPONSES_PROTOCOL,
    ),
    "alysis": {
        **dict.fromkeys(
            ("gpt-6-luna", *_HOSTED_SOL_MODELS, "gpt-6.1-terra"), OPENAI_RESPONSES_PROTOCOL
        ),
        **dict.fromkeys(("claude-sonnet-5-5", "claude-haiku-5-5"), ANTHROPIC_MESSAGES_PROTOCOL),
    },
}


def declared_model_protocol(provider_key: str | None, model: str | None) -> str | None:
    """The protocol this catalog declares for ``model`` on ``provider_key``'s route, or None when
    the model uses the route's own protocol. Aliases resolve to the provider's catalog id."""
    provider = str(provider_key or "").strip().lower()
    declared = _MODEL_ROUTE_PROTOCOLS.get(provider)
    name = str(model or "").strip()
    if not declared or not name:
        return None
    resolved = (catalog_model_for_provider(name, provider) or name).casefold()
    return next(
        (protocol for model_id, protocol in declared.items() if model_id.casefold() == resolved),
        None,
    )


def catalog_model_capabilities(
    model: str,
    provider_key: str | None,
    *,
    protocol: str | None = None,
    route_max_output_tokens: int | None = None,
) -> dict[str, Any]:
    """Offline catalog capacities, with route caps ahead of portable model facts.

    Catalog exports must not pick up a user's environment overrides or contact
    authenticated model endpoints. Unknown fields stay null instead of claiming
    that the generic runtime fallback is a documented model limit.
    """
    canonical = canonical_model_id(model, provider_key)
    metadata = dict(_CANONICAL_MODEL_METADATA.get(canonical or "", {}))
    provider = str(provider_key or "").strip().lower()
    model_id = catalog_model_for_provider(model, provider)
    if model_id is not None:
        metadata.update(_OFFICIAL_PROVIDER_MODEL_METADATA[provider][model_id])
    # The Google provider key also covers the compatibility preset. A paid
    # gateway must affirm this particular route, even on a larger account.
    long_decode = metadata.get("supports_long_decode") is True and (
        (provider == "gemini" and protocol in (None, GEMINI_GENERATE_CONTENT_PROTOCOL))
        or (
            provider == "alysis"
            and type(route_max_output_tokens) is int
            and route_max_output_tokens > metadata["max_output_tokens"]
        )
    )
    if long_decode:
        metadata["max_output_tokens"] = metadata["context_window_tokens"]
    vision = parse_bool(metadata.get("supports_vision"))
    provider_input = parse_positive_int(metadata.get("max_input_tokens"))
    return {
        "context_window_tokens": parse_positive_int(metadata.get("context_window_tokens")),
        **({"provider_max_input_tokens": provider_input} if provider_input else {}),
        "max_output_tokens": parse_positive_int(metadata.get("max_output_tokens")),
        "supports_vision": vision,
        "supports_reasoning": parse_bool(metadata.get("supports_reasoning")),
        "input_modalities": ["text", "image"] if vision else ["text"],
        **({"long_decode": True} if long_decode else {}),
        **(_hosted_image_input(model_id) if provider == "alysis" else {}),
    }


def _hosted_image_input(model_id: str | None) -> dict[str, str]:
    """How the hosted route takes images: native, assisted (GPT-6 Luna reads them), or none.

    A model's own vision does not mean the hosted route accepts images, so every
    hosted model the catalog knows says which one applies. A model it does not
    know says nothing, and the gateway decides.
    """
    if model_id is None:
        return {}
    if model_id in _HOSTED_ASSISTED_IMAGE_MODELS:
        return {"image_input": "assisted", "image_helper": "gpt-6-luna"}
    if model_id in _HOSTED_NATIVE_IMAGE_MODELS:
        return {"image_input": "native"}
    return {"image_input": "none"}


def _lookup_model_override(
    *,
    mapping: Any,
    requested_model: str,
    label: str,
    warnings: list[str],
) -> tuple[str, dict[str, Any]] | None:
    if mapping is None:
        return None
    if not isinstance(mapping, dict):
        warnings.append(f"Ignoring invalid {label}: expected object.")
        return None

    alias_index = _build_model_alias_index(mapping)
    for variant in model_name_variants(requested_model):
        key = alias_index.get(variant.casefold())
        if key is None:
            continue
        raw = mapping.get(key)
        if isinstance(raw, dict):
            return key, raw
        warnings.append(f"Ignoring invalid {label}[{key!r}]: expected object.")
        return None
    return None


def _lookup_endpoint_override(
    *,
    endpoints: Any,
    base_url: str,
    warnings: list[str],
) -> tuple[str, dict[str, Any]] | None:
    if endpoints is None:
        return None
    if not isinstance(endpoints, dict):
        warnings.append("Ignoring invalid model_metadata_overrides.endpoints: expected object.")
        return None

    if base_url in endpoints:
        exact = endpoints.get(base_url)
        if isinstance(exact, dict):
            return base_url, exact
        warnings.append(
            f"Ignoring invalid model_metadata_overrides.endpoints[{base_url!r}]: expected object."
        )
        return None

    normalized_base_url = normalize_base_url(base_url)
    if not normalized_base_url:
        return None
    for endpoint_key, endpoint_value in endpoints.items():
        if not isinstance(endpoint_key, str):
            continue
        if normalize_base_url(endpoint_key) != normalized_base_url:
            continue
        if isinstance(endpoint_value, dict):
            return endpoint_key, endpoint_value
        warnings.append(
            "Ignoring invalid model_metadata_overrides.endpoints"
            f"[{endpoint_key!r}]: expected object."
        )
        return None
    return None


class ModelRegistry:
    def __init__(
        self, *, cfg: AppConfig, api_key: str | None = None, profile: ProfileSpec | None = None
    ) -> None:
        _ = api_key
        self._cfg = cfg
        self._profile = profile
        self.plan_input_limits: dict[str, int] = {}
        self.plan_max_output_tokens: int | None = None
        self.plan_output_limits: dict[str, int] = {}
        self.last_error: str | None = None
        self.last_warnings: list[str] = []
        self.last_source: str | None = None

    def _route_profile(self) -> ProfileSpec:
        from .profiles import get_active_profile

        return self._profile or get_active_profile(self._cfg)

    def _provider_route_identity(self) -> tuple[str | None, str]:
        """Resolve explicit preset route identity without trusting model aliases."""

        try:
            from .profile_presets import find_preset_for_profile

            profile = self._route_profile()
            preset = find_preset_for_profile(profile)
        except Exception:  # noqa: BLE001 - metadata fallback must remain offline-safe
            return None, str(self._cfg.base_url or "").strip()
        provider_key = str(preset.provider_key or "").strip() if preset is not None else ""
        base_url = str(profile.base_url or self._cfg.base_url or "").strip()
        return provider_key or None, base_url

    def _provider_hint(self) -> str | None:
        provider_key, _base_url = self._provider_route_identity()
        return provider_key

    def _resolve_env_layer(self) -> _LayerData:
        layer = _LayerData(name="env")
        for field_name, env_name in _ENV_FIELD_MAP.items():
            raw_value = env_get(env_name)
            if raw_value is None:
                continue
            parsed = _parse_field(field_name, raw_value)
            if parsed is None:
                layer.warnings.append(f"Ignoring invalid {env_name}: {raw_value!r}")
                continue
            layer.values[field_name] = parsed
            layer.field_sources[field_name] = f"env:{env_name}"
        return layer

    def _apply_user_scope(
        self,
        *,
        layer: _LayerData,
        source: str,
        payload: dict[str, Any],
    ) -> None:
        for field_name in _TRACKED_FIELDS:
            if field_name in layer.values:
                continue
            if field_name not in payload:
                continue
            raw_value = payload.get(field_name)
            if raw_value is None:
                continue
            parsed = _parse_field(field_name, raw_value)
            if parsed is None:
                layer.warnings.append(f"Ignoring invalid {field_name} in {source}: {raw_value!r}")
                continue
            layer.values[field_name] = parsed
            layer.field_sources[field_name] = source

    def _resolve_user_layer(self, requested_model: str) -> _LayerData:
        layer = _LayerData(name="user")
        raw_overrides = self._cfg.extra_fields.get("model_metadata_overrides")
        if raw_overrides is None:
            return layer
        if not isinstance(raw_overrides, dict):
            layer.warnings.append("Ignoring invalid model_metadata_overrides: expected object.")
            return layer

        scoped_payloads: list[tuple[str, dict[str, Any]]] = []
        endpoint_match = _lookup_endpoint_override(
            endpoints=raw_overrides.get("endpoints"),
            base_url=(self._profile and self._profile.base_url) or self._cfg.base_url,
            warnings=layer.warnings,
        )
        if endpoint_match is not None:
            endpoint_key, endpoint_payload = endpoint_match
            endpoint_model_match = _lookup_model_override(
                mapping=endpoint_payload.get("models"),
                requested_model=requested_model,
                label=f"model_metadata_overrides.endpoints[{endpoint_key!r}].models",
                warnings=layer.warnings,
            )
            if endpoint_model_match is not None:
                model_key, model_payload = endpoint_model_match
                scoped_payloads.append(
                    (
                        f"user:endpoints[{endpoint_key!r}].models[{model_key!r}]",
                        model_payload,
                    )
                )

            endpoint_default = endpoint_payload.get("default")
            if endpoint_default is not None:
                if isinstance(endpoint_default, dict):
                    scoped_payloads.append(
                        (f"user:endpoints[{endpoint_key!r}].default", endpoint_default)
                    )
                else:
                    layer.warnings.append(
                        "Ignoring invalid model_metadata_overrides.endpoints"
                        f"[{endpoint_key!r}].default: expected object."
                    )

        model_match = _lookup_model_override(
            mapping=raw_overrides.get("models"),
            requested_model=requested_model,
            label="model_metadata_overrides.models",
            warnings=layer.warnings,
        )
        if model_match is not None:
            model_key, model_payload = model_match
            scoped_payloads.append((f"user:models[{model_key!r}]", model_payload))

        default_payload = raw_overrides.get("default")
        if default_payload is not None:
            if isinstance(default_payload, dict):
                scoped_payloads.append(("user:default", default_payload))
            else:
                layer.warnings.append(
                    "Ignoring invalid model_metadata_overrides.default: expected object."
                )

        for source, payload in scoped_payloads:
            self._apply_user_scope(layer=layer, source=source, payload=payload)

        return layer

    def _resolve_bundled_model_catalog_layer(self, requested_model: str) -> _LayerData:
        layer = _LayerData(name=BUNDLED_MODEL_CATALOG_SOURCE)
        provider_hint, route_base_url = self._provider_route_identity()
        try:
            static_meta = resolve_litellm_static_metadata(
                requested_model,
                base_url=route_base_url,
                provider_hint=provider_hint,
            )
        except TypeError as exc:
            # Preserve compatibility with lightweight test/plugin resolvers that
            # implement the older ``(model, *, base_url)`` extension surface.
            if "provider_hint" not in str(exc):
                raise
            static_meta = resolve_litellm_static_metadata(
                requested_model,
                base_url=route_base_url,
            )
        layer.error = static_meta.error
        layer.raw_metadata = static_meta.raw_metadata
        layer.model_name = static_meta.model_key

        values = {
            "context_window_tokens": static_meta.context_window_tokens,
            "max_output_tokens": static_meta.max_output_tokens,
            "supports_vision": static_meta.supports_vision,
            "supports_reasoning": parse_bool(static_meta.raw_metadata.get("supports_reasoning")),
            "input_cost_per_token": static_meta.input_cost_per_token,
            "output_cost_per_token": static_meta.output_cost_per_token,
            "cache_read_input_cost_per_token": static_meta.cache_read_input_cost_per_token,
            "cache_creation_input_cost_per_token": (
                static_meta.cache_creation_input_cost_per_token
            ),
            "cache_creation_5m_input_cost_per_token": (
                static_meta.cache_creation_5m_input_cost_per_token
            ),
            "cache_creation_1h_input_cost_per_token": (
                static_meta.cache_creation_1h_input_cost_per_token
            ),
            "reasoning_output_cost_per_token": static_meta.reasoning_output_cost_per_token,
        }
        for field_name, value in values.items():
            if value is None:
                continue
            layer.values[field_name] = value
            layer.field_sources[field_name] = BUNDLED_MODEL_CATALOG_SOURCE
        return layer

    def _resolve_provider_auth_layer(self, requested_model: str) -> _LayerData:
        """Project the active account's live model catalog into context metadata."""

        layer = _LayerData(name="provider_auth")
        try:
            profile = self._route_profile()
        except Exception:  # noqa: BLE001 - malformed profiles fall through to static metadata
            return layer
        provider_id = str(profile.auth_provider or "").strip()
        if not provider_id:
            return layer
        try:
            from .provider_auth import create_provider_auth

            models = create_provider_auth(provider_id).list_models(refresh=False)
        except Exception as exc:  # noqa: BLE001 - offline startup must remain possible
            layer.warnings.append(f"Subscription model metadata unavailable: {exc}")
            models = ()

        requested_variants = {
            value.casefold() for value in model_name_variants(requested_model) if value
        }
        selected = next(
            (
                model
                for model in models
                if requested_variants.intersection(
                    value.casefold() for value in model_name_variants(model.id) if value
                )
            ),
            None,
        )
        if selected is None and provider_id != "openai-codex":
            return layer

        source = f"provider_auth:{provider_id}"
        static_subscription_model = (
            resolve_chatgpt_codex_static_model(requested_model)
            if provider_id == "openai-codex"
            else None
        )
        if selected is not None:
            layer.model_name = selected.id
        elif static_subscription_model is not None:
            layer.model_name = static_subscription_model.id
            source = f"provider_auth:{provider_id}:{CHATGPT_CODEX_SUBSCRIPTION_CATALOG_SOURCE}"
            layer.warnings.append(
                "Using the bundled ChatGPT subscription capacity snapshot because live "
                "metadata for the selected model is unavailable."
            )
        else:
            layer.model_name = requested_model
            source = f"provider_auth:{provider_id}:conservative-default"
            layer.warnings.append(
                "Using conservative ChatGPT subscription capacity because the selected "
                "model is absent from both live and bundled subscription metadata."
            )

        context_window_tokens = (
            selected.context_window_tokens if selected is not None else None
        ) or (
            static_subscription_model.context_window_tokens
            if static_subscription_model is not None
            else None
        )
        max_output_tokens = (selected.max_output_tokens if selected is not None else None) or (
            static_subscription_model.max_output_tokens
            if static_subscription_model is not None
            else None
        )
        input_modalities = (
            selected.input_modalities
            if selected is not None
            else (
                static_subscription_model.input_modalities
                if static_subscription_model is not None
                else ("text",)
            )
        )
        layer.raw_metadata = {
            "provider_auth": provider_id,
            "subscription_backed": True,
            "input_modalities": list(input_modalities),
        }
        selected_reasoning_efforts = (
            selected.reasoning_efforts
            if selected is not None
            else (
                static_subscription_model.reasoning_efforts
                if static_subscription_model is not None
                else ()
            )
        )
        selected_default_effort = (
            selected.default_reasoning_effort
            if selected is not None
            else (
                static_subscription_model.default_reasoning_effort
                if static_subscription_model is not None
                else None
            )
        )
        if selected is not None or static_subscription_model is not None:
            supports_reasoning = bool(selected_reasoning_efforts or selected_default_effort)
            layer.values["supports_reasoning"] = supports_reasoning
            layer.field_sources["supports_reasoning"] = source
            layer.raw_metadata["supports_reasoning"] = supports_reasoning
        if context_window_tokens is not None:
            layer.values["context_window_tokens"] = context_window_tokens
            layer.field_sources["context_window_tokens"] = source
            layer.raw_metadata["context_window_tokens"] = context_window_tokens
            # The Codex catalog currently omits a response-output ceiling. Keep
            # Alysis Code's existing local reserve without adding a wire-level cap.
            layer.values["max_output_tokens"] = (
                max_output_tokens or DEFAULT_UNKNOWN_MODEL_MAX_OUTPUT_TOKENS
            )
            layer.field_sources["max_output_tokens"] = (
                source if max_output_tokens is not None else f"{source}:local-default"
            )
            layer.raw_metadata["max_output_tokens"] = layer.values["max_output_tokens"]
        if max_output_tokens is not None and "max_output_tokens" not in layer.values:
            layer.values["max_output_tokens"] = max_output_tokens
            layer.field_sources["max_output_tokens"] = source
            layer.raw_metadata["max_output_tokens"] = max_output_tokens
        if provider_id == "openai-codex" and "context_window_tokens" not in layer.values:
            layer.values["context_window_tokens"] = DEFAULT_UNKNOWN_MODEL_CONTEXT_WINDOW_TOKENS
            layer.field_sources["context_window_tokens"] = source
            layer.values["max_output_tokens"] = DEFAULT_UNKNOWN_MODEL_MAX_OUTPUT_TOKENS
            layer.field_sources["max_output_tokens"] = f"{source}:local-default"
            layer.raw_metadata["context_window_tokens"] = layer.values["context_window_tokens"]
            layer.raw_metadata["max_output_tokens"] = layer.values["max_output_tokens"]
        layer.values["supports_vision"] = "image" in input_modalities
        layer.field_sources["supports_vision"] = source
        for field_name in _FLOAT_FIELDS:
            layer.values[field_name] = 0.0
            layer.field_sources[field_name] = f"{source}:included"
        return layer

    def _resolve_official_provider_layer(self, requested_model: str) -> _LayerData:
        layer = _LayerData(name=OFFICIAL_PROVIDER_MODEL_CATALOG_SOURCE)
        provider_key, route_base_url = self._provider_route_identity()
        normalized_provider = str(provider_key or "").strip().lower()
        provider_models = _OFFICIAL_PROVIDER_MODEL_METADATA.get(normalized_provider)
        if provider_models is None:
            return layer
        model_match = _lookup_model_override(
            mapping=provider_models,
            requested_model=requested_model,
            label=f"{OFFICIAL_PROVIDER_MODEL_CATALOG_SOURCE}.{normalized_provider}",
            warnings=layer.warnings,
        )
        if model_match is None:
            return layer

        model_key, payload = model_match
        payload = dict(payload)
        if payload.get("supports_long_decode"):
            capacity = catalog_model_capabilities(
                model_key,
                normalized_provider,
                protocol=self._route_profile().protocol,
                route_max_output_tokens=self.plan_output_limits.get(
                    requested_model, self.plan_output_limits.get(model_key)
                ),
            )
            if capacity.get("long_decode"):
                payload["long_decode"] = True
                payload["max_output_tokens"] = capacity["max_output_tokens"]
        if normalized_provider == "moonshot":
            try:
                route_host = (urlsplit(route_base_url).hostname or "").rstrip(".").lower()
            except ValueError:
                route_host = ""
            if route_host != "api.moonshot.ai":
                # The verified prices are Moonshot's global USD rates. Capacity
                # and capabilities also apply to China, but those prices do not.
                for field_name in _FLOAT_FIELDS:
                    payload.pop(field_name, None)
        source = f"{OFFICIAL_PROVIDER_MODEL_CATALOG_SOURCE}:{normalized_provider}"
        layer.model_name = model_key
        layer.raw_metadata = {
            **payload,
            "provider": normalized_provider,
            "catalog_source": OFFICIAL_PROVIDER_MODEL_CATALOG_SOURCE,
            "catalog_sources": list(
                _OFFICIAL_PROVIDER_MODEL_SOURCES.get(normalized_provider, {}).get(model_key, ())
            ),
        }
        self._apply_user_scope(layer=layer, source=source, payload=payload)
        return layer

    def _resolve_canonical_model_layer(self, requested_model: str) -> _LayerData:
        layer = _LayerData(name=CANONICAL_MODEL_CATALOG_SOURCE)
        provider_key, _route_base_url = self._provider_route_identity()
        normalized_provider = str(provider_key or "").strip().lower()

        canonical_id = canonical_model_id(requested_model, normalized_provider)
        if canonical_id is None:
            return layer

        payload = _CANONICAL_MODEL_METADATA.get(canonical_id)
        if payload is None:
            return layer
        source = f"{CANONICAL_MODEL_CATALOG_SOURCE}:{canonical_id}"
        layer.raw_metadata = {
            **payload,
            "canonical_model": canonical_id,
            "canonical_catalog_sources": list(_CANONICAL_MODEL_SOURCES.get(canonical_id, ())),
        }
        self._apply_user_scope(layer=layer, source=source, payload=payload)
        return layer

    def _resolve_builtin_layer(self, requested_model: str) -> _LayerData:
        layer = _LayerData(name="built_in")
        model_match = _lookup_model_override(
            mapping=_BUILT_IN_MODEL_METADATA,
            requested_model=requested_model,
            label="built_in_model_catalog",
            warnings=layer.warnings,
        )
        if model_match is None:
            return layer

        model_key, payload = model_match
        layer.model_name = model_key
        layer.raw_metadata = dict(payload)
        self._apply_user_scope(layer=layer, source="built_in", payload=payload)
        return layer

    def _resolve_learned_layer(self, requested_model: str) -> _LayerData:
        _ = requested_model
        # Placeholder layer for deterministic precedence; learned cache is not implemented yet.
        return _LayerData(name="learned")

    def _resolve_field_value(self, field_name: str, layers: list[_LayerData]) -> tuple[Any, str]:
        for layer in layers:
            if field_name not in layer.values:
                continue
            value = layer.values[field_name]
            if value is None:
                continue
            return value, layer.field_sources.get(field_name, layer.name)
        return _FALLBACKS[field_name], "fallback"

    def get(self, model_name: str, *, include_provider_auth: bool = True) -> ModelMeta:
        requested = model_name.strip() or self._cfg.model.strip() or "unknown-model"
        warnings: list[str] = []
        if "model_capabilities" in self._cfg.extra_fields:
            warnings.append(_DEPRECATED_MODEL_CAPABILITIES_WARNING)

        env_layer = self._resolve_env_layer()
        user_layer = self._resolve_user_layer(requested)
        provider_auth_layer = (
            self._resolve_provider_auth_layer(requested)
            if include_provider_auth
            else _LayerData(name="provider_auth")
        )
        official_provider_layer = self._resolve_official_provider_layer(requested)
        bundled_catalog_layer = self._resolve_bundled_model_catalog_layer(requested)
        canonical_model_layer = self._resolve_canonical_model_layer(requested)
        route_provider, route_base_url = self._provider_route_identity()
        active_provider = (
            str(route_provider or known_provider_key_from_base_url(route_base_url) or "")
            .strip()
            .lower()
        )
        bundled_provider = (
            str(bundled_catalog_layer.raw_metadata.get("litellm_provider") or "").strip().lower()
        )
        catalog_route_provider = (
            str(bundled_catalog_layer.raw_metadata.get("catalog_provider_hint") or "")
            .strip()
            .lower()
            or bundled_provider
        )
        if catalog_route_provider and catalog_route_provider != active_provider:
            # Catalog prices belong to the route selected by the catalog lookup.
            # A model-name match may still supply portable capability data, but
            # it cannot establish prices for an unrelated compatible endpoint.
            for field_name in _FLOAT_FIELDS:
                bundled_catalog_layer.values.pop(field_name, None)
                bundled_catalog_layer.field_sources.pop(field_name, None)
            bundled_catalog_layer.raw_metadata = {}
        built_in_layer = self._resolve_builtin_layer(requested)
        learned_layer = self._resolve_learned_layer(requested)
        layers = [
            env_layer,
            user_layer,
            provider_auth_layer,
            official_provider_layer,
            canonical_model_layer,
            bundled_catalog_layer,
            built_in_layer,
            learned_layer,
        ]

        for layer in layers:
            warnings.extend(layer.warnings)

        field_sources: dict[str, str] = {}
        resolved_fields: dict[str, Any] = {}
        for field_name in _TRACKED_FIELDS:
            value, source = self._resolve_field_value(field_name, layers)
            resolved_fields[field_name] = value
            field_sources[field_name] = source

        context_window_tokens = (
            parse_positive_int(resolved_fields["context_window_tokens"])
            or _FALLBACKS["context_window_tokens"]
        )
        max_output_tokens = (
            parse_positive_int(resolved_fields["max_output_tokens"])
            or _FALLBACKS["max_output_tokens"]
        )
        supports_vision = (
            parse_bool(resolved_fields["supports_vision"])
            if resolved_fields["supports_vision"] is not None
            else _FALLBACKS["supports_vision"]
        )
        if supports_vision is None:
            supports_vision = _FALLBACKS["supports_vision"]
        supports_reasoning = (
            parse_bool(resolved_fields["supports_reasoning"])
            if resolved_fields["supports_reasoning"] is not None
            else None
        )
        input_cost_per_token = (
            parse_non_negative_float(resolved_fields["input_cost_per_token"])
            if resolved_fields["input_cost_per_token"] is not None
            else None
        )
        output_cost_per_token = (
            parse_non_negative_float(resolved_fields["output_cost_per_token"])
            if resolved_fields["output_cost_per_token"] is not None
            else None
        )
        cache_read_input_cost_per_token = (
            parse_non_negative_float(resolved_fields["cache_read_input_cost_per_token"])
            if resolved_fields["cache_read_input_cost_per_token"] is not None
            else None
        )
        cache_creation_input_cost_per_token = (
            parse_non_negative_float(resolved_fields["cache_creation_input_cost_per_token"])
            if resolved_fields["cache_creation_input_cost_per_token"] is not None
            else None
        )
        cache_creation_5m_input_cost_per_token = (
            parse_non_negative_float(resolved_fields["cache_creation_5m_input_cost_per_token"])
            if resolved_fields["cache_creation_5m_input_cost_per_token"] is not None
            else None
        )
        cache_creation_1h_input_cost_per_token = (
            parse_non_negative_float(resolved_fields["cache_creation_1h_input_cost_per_token"])
            if resolved_fields["cache_creation_1h_input_cost_per_token"] is not None
            else None
        )
        reasoning_output_cost_per_token = (
            parse_non_negative_float(resolved_fields["reasoning_output_cost_per_token"])
            if resolved_fields["reasoning_output_cost_per_token"] is not None
            else None
        )

        # Keep the actual output ceiling. Input planning is a separate decision.
        if max_output_tokens >= context_window_tokens:
            warnings.append("Input and output use a shared window.")
            max_output_tokens = context_window_tokens

        # Read an independent input cap only from the source that supplied the
        # window. Merged metadata can include lower-priority or unrelated routes.
        window_layer = next(
            (layer for layer in layers if layer.values.get("context_window_tokens") is not None),
            None,
        )
        provider_input = (
            parse_positive_int(window_layer.raw_metadata.get("max_input_tokens"))
            if window_layer is not None
            else None
        )

        key_fallback = (
            field_sources.get("context_window_tokens") == "fallback"
            or field_sources.get("max_output_tokens") == "fallback"
        )
        if key_fallback:
            warnings.append(_FALLBACK_WARNING)

        all_sources = {field_sources.get(field_name, "fallback") for field_name in _TRACKED_FIELDS}
        overall_source = next(iter(all_sources)) if len(all_sources) == 1 else "mixed"

        resolved_model_name = next(
            (
                layer.model_name
                for layer in layers
                if layer.values and isinstance(layer.model_name, str) and layer.model_name.strip()
            ),
            requested,
        )

        final_warnings = tuple(_dedupe_warnings(warnings))
        self.last_error = bundled_catalog_layer.error if key_fallback else None
        self.last_warnings = list(final_warnings)
        self.last_source = overall_source

        raw_metadata = dict(bundled_catalog_layer.raw_metadata)
        raw_metadata.update(canonical_model_layer.raw_metadata)
        raw_metadata.update(official_provider_layer.raw_metadata)
        raw_metadata.update(provider_auth_layer.raw_metadata)
        # A saved alias shares the grant of its registered hosted route.
        route_id = (
            catalog_model_for_provider(requested, "alysis") or requested
            if self.plan_input_limits or self.plan_output_limits
            else requested
        )
        plan_input = self.plan_input_limits.get(requested, self.plan_input_limits.get(route_id))
        plan_output = paid_output_ceiling(
            route_id,
            self.plan_max_output_tokens,
            self.plan_output_limits.get(requested, self.plan_output_limits.get(route_id)),
        )
        # A local override can narrow a paid route but cannot expand its published ceiling.
        if plan_output and (
            route_output := official_provider_layer.values.get("max_output_tokens")
        ):
            plan_output = min(plan_output, route_output)
        return ModelMeta(
            model_name=resolved_model_name,
            context_window_tokens=context_window_tokens,
            max_output_tokens=max_output_tokens,
            max_input_tokens=plan_input,
            provider_max_input_tokens=provider_input,
            plan_output_ceiling=plan_output,
            long_decode=official_provider_layer.raw_metadata.get("long_decode") is True,
            input_cost_per_token=input_cost_per_token,
            output_cost_per_token=output_cost_per_token,
            cache_read_input_cost_per_token=cache_read_input_cost_per_token,
            cache_creation_input_cost_per_token=cache_creation_input_cost_per_token,
            cache_creation_5m_input_cost_per_token=cache_creation_5m_input_cost_per_token,
            cache_creation_1h_input_cost_per_token=cache_creation_1h_input_cost_per_token,
            reasoning_output_cost_per_token=reasoning_output_cost_per_token,
            raw_metadata=raw_metadata,
            source=overall_source,
            supports_vision=bool(supports_vision),
            supports_reasoning=supports_reasoning,
            field_sources=field_sources,
            warnings=final_warnings,
            provider_key=self._provider_hint(),
            max_tool_count=parse_positive_int(resolved_fields["max_tool_count"]),
            max_image_count=parse_positive_int(resolved_fields["max_image_count"]),
            max_image_bytes=parse_positive_int(resolved_fields["max_image_bytes"]),
        )


def resolve_model_provider_key(
    *,
    cfg: AppConfig,
    model_name: str,
    base_url: str | None = None,
    profile_name: str | None = None,
) -> str | None:
    requested_model = str(model_name or "").strip()
    resolved_base_url = base_url or getattr(cfg, "base_url", None)
    try:
        from .profile_presets import find_preset_for_base_url

        preset = find_preset_for_base_url(str(resolved_base_url or ""))
    except Exception:  # noqa: BLE001 - provider inference remains best effort
        preset = None
    preset_provider = str(preset.provider_key or "").strip() if preset is not None else ""
    if preset_provider:
        return preset_provider

    url_provider = _provider_key_from_base_url(resolved_base_url)
    if url_provider == "openrouter":
        return url_provider

    if requested_model:
        meta = ModelRegistry(cfg=cfg).get(requested_model)
        provider = str(meta.raw_metadata.get("litellm_provider") or "").strip()
        if provider:
            return provider
        resolved_model = str(meta.model_name or "").strip()
        if "/" in resolved_model:
            return resolved_model.split("/", 1)[0].strip() or None

    if url_provider:
        return url_provider

    profile_provider = str(profile_name or "").strip()
    if profile_provider and profile_provider.lower() != "default":
        return profile_provider

    if "/" in requested_model:
        return requested_model.split("/", 1)[0].strip() or None
    return requested_model or None


def _provider_key_from_base_url(base_url: str | None) -> str | None:
    raw = str(base_url or "").strip()
    if not raw:
        return None
    try:
        hostname = (urlsplit(raw).hostname or "").rstrip(".").lower()
    except ValueError:
        return None
    if not hostname:
        return None
    known_provider = known_provider_key_from_base_url(raw)
    if known_provider:
        return known_provider
    parts = [
        part
        for part in hostname.split(".")
        if part and part not in {"api", "ai", "www", "com", "v1", "v1beta"}
    ]
    return parts[-1] if parts else hostname


def model_reads_images(cfg: AppConfig) -> bool:
    """Whether the session's model takes images, by its declared vision capability. Unknown
    models read text only, so an image never reaches a model that would refuse the request."""
    meta = ModelRegistry(cfg=cfg).get(cfg.model, include_provider_auth=False)
    return meta.supports_vision is True
