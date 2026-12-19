"""Canonical product identity and runtime locations for Alysis Code."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

PRODUCT_NAME = "Alysis Code"
CANONICAL_APP_NAME = "alysis"
CANONICAL_SERVER_APP_NAME = "alysis-code-server"
PYTHON_PACKAGE_NAME = "alysis-code"
PROJECT_SOURCE_URL = "https://github.com/AlysisAi/AlysisCode"
ENV_PREFIX = "ALYSIS_"
PROJECT_DIR_NAME = ".alysis"
PLUGIN_MANIFEST_NAME = "alysis-plugin.toml"


def env_get(name: str, default: str | None = None) -> str | None:
    """Read an environment variable using its canonical name."""
    return env_get_from(os.environ, name, default)


def env_get_from(environ: Mapping[str, str], name: str, default: str | None = None) -> str | None:
    """Read a canonical environment variable from an injected mapping."""
    return environ.get(name, default)


def canonical_user_config_dir() -> Path:
    from platformdirs import user_config_dir

    return Path(user_config_dir(CANONICAL_APP_NAME, CANONICAL_APP_NAME))


def canonical_user_data_dir() -> Path:
    from platformdirs import user_data_dir

    return Path(user_data_dir(CANONICAL_APP_NAME, CANONICAL_APP_NAME))


def canonical_server_data_dir() -> Path:
    from platformdirs import user_data_dir

    return Path(user_data_dir(CANONICAL_SERVER_APP_NAME, CANONICAL_APP_NAME))


def plugin_manifest_candidates() -> tuple[str, ...]:
    return (PLUGIN_MANIFEST_NAME,)
