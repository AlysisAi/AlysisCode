"""Keep what one test puts into the chat modules out of the next one.

The chat modules copy functions from the CLI module, and from each other, into their own
globals while they run. When a test replaces one of those functions and then runs the chat,
monkeypatch undoes its own change but not the copies. A later test in the same process would
run against the replacement: a session switched to read only would keep its writing tools.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from importlib import import_module
from typing import Any

_COPYING_MODULES = (
    "alysis_code.cli_impl.chat",
    "alysis_code.cli_impl.chat.commands",
    "alysis_code.cli_impl.chat.loop",
    "alysis_code.cli_impl.chat.rendering",
    "alysis_code.cli_impl.chat_resume",
)
# What the modules remember about their copies. It has to match the copies.
_COPY_RECORDS = (
    "_PROTECTED_COMMAND_GLOBAL_NAMES",
    "_PROTECTED_GLOBAL_NAMES",
    "_PROTECTED_RENDERING_GLOBAL_NAMES",
    "_PUBLIC_LOOP_COPY_VALUES",
    "_SYNCED_COMMAND_GLOBAL_VALUES",
)


def chat_module_globals() -> list[dict[str, Any]]:
    from alysis_code import cli
    from alysis_code.cli_impl.commands import _materialize_cli_globals

    # Loaded for the first time inside a test, the CLI module would keep that test's functions.
    _materialize_cli_globals(cli)
    return [vars(import_module(name)) for name in _COPYING_MODULES]


@contextmanager
def restored_chat_modules() -> Iterator[None]:
    modules = chat_module_globals()
    records = [
        module[name]
        for module in modules
        for name in _COPY_RECORDS
        if isinstance(module.get(name), dict | set)
    ]
    saved = [(target, target.copy()) for target in (*modules, *records)]
    try:
        yield
    finally:
        for target, before in saved:
            if isinstance(target, set):
                target.intersection_update(before)
                target.update(before)
                continue
            for name in target.keys() - before.keys():
                del target[name]
            for name, value in before.items():
                if target.get(name, saved) is not value:
                    target[name] = value
