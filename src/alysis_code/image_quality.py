"""Picture qualities an image request can name.

Kept apart from ``config`` so modules that only describe tools (the tool registry, which trust
discovery reads) never load provider configuration.
"""

from __future__ import annotations

# Every picture quality an image request can name, from the provider's own choice to its most
# detailed. A connection may accept fewer (config.ImageGenerationConfig.qualities).
IMAGE_QUALITIES: tuple[str, ...] = ("auto", "low", "medium", "high", "xhigh", "max")
DEFAULT_IMAGE_QUALITY = "medium"
