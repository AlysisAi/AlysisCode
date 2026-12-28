"""Start a part of this engine as a program of its own."""

from __future__ import annotations

import sys
from pathlib import Path

from .one_file_modules import loader_code

# The program loads this package from its own folder instead of letting Python search
# sys.path for it. In an editable install that search lists the checkout around the
# package, which the sandbox does not grant: only the package and the interpreter's
# installations are readable there. The folder travels as hex so that no quote or
# other character in it can change how a shell or launcher splits the command.
_BOOTSTRAP = (
    "import importlib.util, os, runpy, sys; "
    "package = bytes.fromhex({package_hex!r}).decode('utf-8'); "
    "spec = importlib.util.spec_from_file_location("
    "'alysis_code', os.path.join(package, '__init__.py'), submodule_search_locations=[package]); "
    "module = importlib.util.module_from_spec(spec); "
    "sys.modules['alysis_code'] = module; "
    "spec.loader.exec_module(module); "
    "runpy.run_module({module!r}, run_name='__main__', alter_sys=True)"
)


def engine_program(module: str, flag: str) -> list[str]:
    """The command for ``module``. The packaged engine knows it by ``flag``
    (scripts/release/managed_cli_entry.py)."""
    if getattr(sys, "frozen", False):
        return [sys.executable, flag]
    package = Path(__file__).resolve().parent
    package_hex = str(package).encode("utf-8").hex()
    code = loader_code(package) + _BOOTSTRAP.format(package_hex=package_hex, module=module)
    return [sys.executable, "-I", "-B", "-c", code]
