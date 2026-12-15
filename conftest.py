"""Isolate the engine and internal pytest suites from the host credential store."""

import tempfile

import keyring.core
import pytest
from keyring.backends.null import Keyring


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # Collection and subprocesses need a safe default before any test fixture runs.
    directory = tempfile.TemporaryDirectory(prefix="alysis-test-config-")
    config.add_cleanup(directory.cleanup)
    patch = pytest.MonkeyPatch()
    config.add_cleanup(patch.undo)
    patch.setenv("ALYSIS_CONFIG_DIR", directory.name)
    patch.setenv("ALYSIS_OAUTH_KEY_SOURCE", "filesystem-random")
    # Diagnostics probe keyring directly. Cover children and an already initialized
    # backend in an embedded pytest run without resolving the host backend to save it.
    patch.setenv("PYTHON_KEYRING_BACKEND", "keyring.backends.null.Keyring")
    patch.setattr(keyring.core, "_keyring_backend", Keyring())
